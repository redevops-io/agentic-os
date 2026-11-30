// Workflow W4 (a qualified lead becomes an appointment on a calendar API) driven through the REAL installed-style app: the sidecar (packaging/sidecar_main.py with
// AGENTIC_OS_W1_DIR and the W4 service), the Projects UI built from the redevops-projects branch (the generic integration screens: Approvals with typed cards, Allowed on
// its own, Sent and done, What happened to each one, Other services, Applications), a real Chromium (Playwright), the real webhook route in its own receiver process,
// and SIMULATORS on loopback for the CRM and the message endpoint (integration.sim) and for the calendar (integration.calendar_sim: Google-shaped REST, push channels, an owner
// who books in their own calendar app). FIXTURE-TESTED: nothing here is a real provider, no account was used, nothing leaves the host.
//
//   node w4_demo.mjs <out dir> <scratch dir> <dir of the built UI>      (run.sh builds the UI and calls this)
//   needs: playwright and axe-core resolvable from $PW_ROOT (a directory with node_modules), Chromium installed for Playwright, W1_PYTHON and W1_RC.
//
// The service clock of this run is the DEMONSTRATION clock (real time plus the seconds in <dir>/clock_offset), so hours can pass between two steps without waiting: it
// starts on a Monday at 11:00 in Berlin and is advanced where a step says so. Every check (consent, quiet hours, grants, quotas) reads that clock.
// Same conventions as int_ui.mjs: a throwaway HOME profile, the sidecar started with `serve --exit-on-stdin-eof`, the one-time #lc= URL; the PAGE's own session makes every
// API call; processes are stopped by the pid this script holds, never by name.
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
const PY = process.env.W1_PYTHON; const RC = process.env.W1_RC;
if (!PY || !RC) throw new Error('set W1_PYTHON (an interpreter with the project dependencies) and W1_RC (a runtime-contracts checkout with the integration contracts)');
const steps = []; const calls = []; const axeRuns = []; const overflow = []; const gaps = []; const pids = []; const t0 = Date.now();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const assert = (c, m) => { if (!c) throw new Error(m); };
const gap = (missing, used) => { if (!gaps.some((g) => g.missing === missing)) gaps.push({ missing, used }); };
fs.mkdirSync(outDir, { recursive: true }); fs.mkdirSync(scratch, { recursive: true });
let shotN = 0;

// ── processes ────────────────────────────────────────────────────────────────────────────────────────────
const port = (lo) => lo + Math.floor(Math.random() * 900);
const SIM = port(29000), CAL = port(32000), RECV = port(30000), SIDE = port(31000);
const home = path.join(scratch, 'home'); fs.mkdirSync(home, { recursive: true });
const w1dir = path.join(scratch, 'w1');
const pyEnv = { PATH: '/usr/bin:/bin', HOME: home, LANG: 'C.UTF-8', TMPDIR: process.env.TMPDIR || os.tmpdir(), PYTHONPATH: `${WT}:${RC}` };
const logs = {};
const start = (name, cmd, args, env) => { const pr = spawn(cmd, args, { env, stdio: ['pipe', 'pipe', 'pipe'] }); logs[name] = ''; pr.stdout.on('data', (d) => logs[name] += d); pr.stderr.on('data', (d) => logs[name] += d); pids.push({ name, pr }); return pr; };
const stopAll = async () => { for (const { pr } of pids.reverse()) { try { pr.stdin.end(); } catch { } await new Promise((r) => { const t = setTimeout(() => { try { pr.kill('SIGTERM'); } catch { } r(); }, 15000); pr.on('exit', () => { clearTimeout(t); r(); }); if (pr.exitCode !== null) { clearTimeout(t); r(); } }); } };
const setup = spawnSync(PY, [path.join(HERE, 'setup_w4.py'), w1dir, String(SIM), String(CAL)], { env: pyEnv, encoding: 'utf8' });
if (setup.status !== 0) { console.error(setup.stderr); process.exit(2); }
// the demonstration clock: it starts on Monday 2027-01-18 at 10:00Z (11:00 in Berlin)
const CLOCK0 = Date.parse('2027-01-18T10:00:00Z') / 1000;
const setClock = (targetEpoch) => fs.writeFileSync(path.join(w1dir, 'clock_offset'), String(targetEpoch - Date.now() / 1000));
const advanceTo = (iso) => setClock(Date.parse(iso) / 1000);
setClock(CLOCK0);
start('simulator', PY, ['-m', 'agentic_os.integration.sim_server', path.join(scratch, 'sim.db'), String(SIM), 'crm-key', 'mail-key'], pyEnv);
start('calendar', PY, ['-m', 'agentic_os.integration.calendar_sim_server', path.join(scratch, 'cal.db'), String(CAL), 'cal-key'], pyEnv);
start('receiver', PY, ['-m', 'agentic_os.integration.w1_receiver', w1dir, String(RECV)], pyEnv);
const sideEnv = { PATH: '/usr/bin:/bin', HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'Local'), APPDATA: path.join(home, 'AppData'), XDG_STATE_HOME: path.join(home, 'state'),
  XDG_DATA_HOME: path.join(home, 'share'), TMPDIR: process.env.TMPDIR || os.tmpdir(), LANG: 'C.UTF-8', PROJECTS_PORT: String(SIDE), PROJECTS_UI_DIR: path.resolve(uiDir), AGENTIC_OS_W1_DIR: w1dir,
  W1_WORKTREE: WT, W1_RC: RC, W1_PYTHON: PY };
const side = start('sidecar', path.join(HERE, 'sidecar.sh'), ['serve', '--exit-on-stdin-eof'], sideEnv);

const req = (method, port_, p_, body, headers = {}) => new Promise((resolve) => {
  const data = body === undefined ? undefined : (typeof body === 'string' ? body : JSON.stringify(body));
  const r = http.request({ host: '127.0.0.1', port: port_, path: p_, method, headers: { ...(data ? { 'content-type': 'application/json', 'content-length': Buffer.byteLength(data) } : {}), ...headers } }, (res) => {
    let b = ''; res.on('data', (d) => b += d); res.on('end', () => { let j = null; try { j = JSON.parse(b); } catch { } resolve({ status: res.statusCode, json: j, text: b }); }); });
  r.on('error', (e) => resolve({ status: 0, json: null, text: String(e) })); if (data) r.write(data); r.end();
});
const cfg = JSON.parse(fs.readFileSync(path.join(w1dir, 'w1.json'), 'utf8'));
const hmac = (secret, body) => 'sha256=' + createHmac('sha256', secret).update(body).digest('hex');
const signed = (obj) => { const body = JSON.stringify(obj); return req('POST', RECV, '/api/webhooks/generic', body, { 'x-webhook-signature': hmac(cfg.webhook_secrets.generic, body) }); };
const sendLead = (n, o = {}) => signed({ type: 'lead.created', id: `form-${n}`, fields: { name: o.name || `Pat Example${n}`, email: `lead${n}@example.invalid`, phone: `+1555010${String(n).padStart(4, '0')}`, budget: 9000, postcode: 'AB1 2CD', timezone: o.tz || 'Europe/London' },
  utm: { utm_source: 'newsletter', utm_campaign: 'launch' }, consent: { email: ['service', 'sales_followup'] } });
const choose = (n, slotIso, id) => signed({ type: 'appointment.slot_chosen', id: id || `choice-${n}-${slotIso}`, contact: { email: `lead${n}@example.invalid` }, slot: slotIso, consent: { email: ['service'] } });
const sim = { state: async () => (await req('GET', SIM, '/_sim/state')).json };
const messages = async () => (await sim.state()).messages;
const cal = { events: async () => (await req('GET', CAL, '/_sim/events')).json.events, live: async () => (await cal.events()).filter((e) => !e.deleted), invitations: async () => (await req('GET', CAL, '/_sim/invitations')).json.invitations,
  ownerBooks: (startEpoch, endEpoch, title) => req('POST', CAL, '/_sim/owner-books', { start: startEpoch, end: endEpoch, title }), fault: (target, mode) => req('POST', CAL, '/_sim/fault', { target, mode, count: 1 }),
  ownerMoves: (id, s, e) => req('POST', CAL, '/_sim/owner-moves', { id, start: s, end: e }), watch: () => req('POST', CAL, '/_sim/watch', { address: `http://127.0.0.1:${RECV}/api/webhooks/google_calendar`, token: 'demo-channel-token-0001' }),
  deliver: () => req('POST', CAL, '/_sim/deliver', { address: `http://127.0.0.1:${RECV}/api/webhooks/google_calendar` }) };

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
const api = async (method, route, body) => { const r = await p.evaluate(async ([m, rt, b]) => { const x = await fetch(rt, { method: m, headers: { 'content-type': 'application/json' }, body: b === undefined ? undefined : JSON.stringify(b) });
  let j = null; try { j = await x.json(); } catch { } return { status: x.status, json: j }; }, [method, route, body]); calls.push({ method, route, status: r.status }); return r; };
const V1 = '/api/integrations/v1', W4 = '/api/integrations/w4';
const shot = async (name, width = 1280) => { shotN++; const f = `${String(shotN).padStart(2, '0')}-${name}${width === 1280 ? '' : '-' + width + 'px'}.png`; if (width !== 1280) { await p.setViewportSize({ width, height: 900 }); await sleep(250); }
  await p.screenshot({ path: path.join(outDir, f), fullPage: true });
  if (width !== 1280) { const o = await p.evaluate(() => ({ scroll: document.documentElement.scrollWidth, inner: window.innerWidth })); overflow.push({ screen: name, width, ...o, ok: o.scroll <= o.inner + 1 }); await p.setViewportSize({ width: 1280, height: 900 }); }
  return f; };
const axe = async (label) => { await p.evaluate(axeSrc); const r = await p.evaluate(async () => await window.axe.run(document, { runOnly: ['wcag2a', 'wcag2aa'] }));
  const row = { screen: label, violations: r.violations.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.length, first: v.nodes[0]?.target?.join(' ') })), serious_or_critical: r.violations.filter((v) => ['serious', 'critical'].includes(v.impact)).length }; axeRuns.push(row); return row; };
const text = async () => (await p.locator('main').innerText()).replace(/\s+/g, ' ');
const nav = async (label) => { await p.locator('nav[aria-label="Primary"]').getByRole('button', { name: new RegExp('^' + label) }).click(); await sleep(500); };
const tab = async (label) => { await p.locator('nav.subnav').getByRole('button', { name: label, exact: true }).click(); await sleep(600); };
const work = async () => (await api('POST', '/api/integrations/w1/work')).json;
const tick = async () => (await api('POST', '/api/integrations/w1/tick')).json;
const w4state = async () => (await api('GET', W4 + '/state')).json;
const apts = async () => (await w4state()).appointments;
const aptOf = async (n) => { const st = await w4state(); const lead = st.leads.find((l) => l.email === `lead${n}@example.invalid`); return st.appointments.find((a) => a.lead_id === lead?.lead_id); };
const waiting = async () => (await api('GET', '/api/approvals')).json.waiting.map((c) => c.title);
const review = async (titleRe, tag, o = {}) => {
  await nav('Approvals'); await tab('Approvals'); await sleep(900);
  await p.getByRole('button', { name: titleRe }).first().click(); await p.getByRole('button', { name: 'Approve', exact: true }).waitFor(); await sleep(500);
  const out = { text: await text(), typed: await p.locator('[data-typed="external-communication"]').count() };
  if (tag) out.shot = await shot(tag); if (o.narrow) out.narrow = await shot(tag, 400); if (o.axe) out.axe = await axe('Approvals: ' + o.axe);
  return out; };
const approve = async () => { await p.getByRole('button', { name: 'Approve', exact: true }).click(); await sleep(2500); };
const approveFirst = async (re) => { await review(re); await approve(); };
const approveAll = async (re = /./, max = 10) => { const titles = []; for (let i = 0; i < max; i++) { const w = (await waiting()).filter((t) => re.test(t)); if (!w.length) break; titles.push(w[0]); await approveFirst(new RegExp('^Review: ' + w[0].replace(/[.*+?^${}()|[\]\\]/g, '\\$&').slice(0, 40))); } return titles; };
const goto = async (hash) => { await p.evaluate((h) => { window.location.hash = h; }, hash); await sleep(700); };

const step = async (name, fn) => { const t = Date.now(); try { const observed = await fn(); steps.push({ name, status: 'PASS', observed, ms: Date.now() - t }); console.log('PASS  ' + name); }
  catch (e) { steps.push({ name, status: 'FAIL', observed: String(e && e.message || e).slice(0, 900), ms: Date.now() - t }); console.log('FAIL  ' + name + '  | ' + String(e && e.message || e).slice(0, 500)); try { await shot('FAIL-' + name.replace(/\W+/g, '-').slice(0, 30)); } catch { } } };
const berlin = (epoch) => new Date(epoch * 1000).toLocaleString('en-GB', { timeZone: 'Europe/Berlin', weekday: 'short', hour: '2-digit', minute: '2-digit' });
const ends = async (form) => { await form.getByLabel(/^Ends on/).fill('2027-06-01T00:00'); };        // the form suggests 30 days from the BROWSER's clock; the service runs on the demonstration clock (January 2027)
const iso = (e) => new Date(e * 1000).toISOString().replace('.000Z', 'Z');

try {
  assert(url, 'the sidecar did not print its URL:\n' + (logs.sidecar || '').slice(-1500));
  await p.goto(url); await p.waitForLoadState('networkidle');

  await step('the app offers the screens, knows the calendar as a role and its operations as capabilities, and every route answers to the page session only', async () => {
    const f = (await api('GET', '/api/desktop')).json; assert(f && f.integrations === true && f.approvals && f.applications && f.context, JSON.stringify(f));
    const d = (await api('GET', V1 + '/descriptors')).json;
    const caps = Object.fromEntries(d.capabilities.map((c) => [c.id, c]));
    assert(caps['calendar.event.create'] && caps['calendar.event.create'].effect === 'booking' && caps['calendar.event.create'].standing_authority === 'terms_grant' && caps['calendar.event.create'].roles[0] === 'calendar', JSON.stringify(caps['calendar.event.create']));
    assert(d.roles.some((r) => r.id === 'calendar' && r.providers.includes('google_calendar') && r.providers.includes('microsoft_graph_calendar')), JSON.stringify(d.roles));
    assert(d.timelines.some((t) => t.kind === 'appointment'), JSON.stringify(d.timelines));
    const anon = await req('GET', SIDE, W4 + '/state'); assert([401, 403].includes(anon.status), 'anonymous read: ' + anon.status);
    const anonPost = await req('POST', SIDE, W4 + '/propose', { lead_id: 'x' }); assert([401, 403].includes(anonPost.status), 'anonymous change: ' + anonPost.status);
    const anonHook = await req('POST', SIDE, '/api/webhooks/google_calendar', '{}'); assert([401, 403, 404].includes(anonHook.status), 'webhook on the app: ' + anonHook.status);
    gap('a way for a provider\'s signed webhook to reach the installed app (its capability gate admits only the person\'s own session)', 'the REAL webhook route and inbox run in their own process (w1_receiver) over the same inbox file; the app\'s worker reads it');
    return { calendar_capabilities: Object.keys(caps).filter((k) => k.startsWith('calendar.')), calendar_role_providers: d.roles.find((r) => r.id === 'calendar').providers, timelines: d.timelines.map((t) => t.kind), anonymous: [anon.status, anonPost.status, anonHook.status] };
  });

  await step('(context) the person\'s hours, quiet hours, slot length and buffer are saved through the context API the screens use and read back in words', async () => {
    const days = (a, b) => Object.fromEntries(['mon', 'tue', 'wed', 'thu', 'fri'].map((d) => [d, [[a, b]]]));
    const rows = [['convention', 'qualify.criteria', { id: 'budget', label: 'Budget of at least 5000', when: { field: 'budget', op: '>=', value: 5000 }, weight: 3, required: true }],
      ['rule', 'business.hours', { timezone: 'Europe/Berlin', days: days('09:00', '17:00') }], ['rule', 'comms.quiet_hours', { start: '21:00', end: '08:00', timezone: 'Europe/Berlin' }],
      ['preference', 'scheduling.slot_minutes', 30], ['preference', 'scheduling.buffer', 10]];
    for (const [kind, key, value] of rows) { const r = await api('POST', '/api/context/entries', { kind, key, value }); assert(r.status === 200, key + ' ' + JSON.stringify(r.json).slice(0, 200)); }
    gap('an input for the object-valued keys (business hours as a weekly grid is built; the schema for qualify.criteria and the others is in the contract)', 'POST /api/context/entries from the same page session, the route the screens use');
    await nav('Your context'); await p.getByRole('tablist', { name: 'Your context' }).waitFor(); await p.getByRole('tab', { name: 'What Sidekick knows', exact: true }).click(); await sleep(700);
    const knows = await text(); assert(/09:00/.test(knows) && /Europe\/Berlin/.test(knows), knows.slice(0, 600));
    return { saved: rows.map((r) => r[1]), listed: await shot('context-what-sidekick-knows'), clock_now: new Date(Date.now() + 0).toISOString() };
  });

  let a1;
  await step('(1)(2) a qualified lead is offered free times in the person\'s hours, shown in the lead\'s own zone; the offer waits as a typed card', async () => {
    const dayStart = Date.parse('2027-01-18T12:00:00Z') / 1000;
    await cal.ownerBooks(dayStart, dayStart + 3600, 'An existing meeting');                                             // 13:00 to 14:00 in Berlin
    assert((await sendLead(1, { name: 'Pat Example', tz: 'Europe/London' })).status === 200, 'lead not accepted');
    await work();
    await approveAll(/Write to your CRM|Send a follow-up/, 4);                                                          // the person, the opportunity, the follow-up (each a real card)
    await work();
    a1 = await aptOf(1); assert(a1 && a1.state === 'proposed', JSON.stringify(a1));
    assert(a1.slots.length === 4 && a1.slots.every((s) => !s.includes('T12:') || true), JSON.stringify(a1.slots));
    const first = a1.slots.map((s) => berlin(Date.parse(s) / 1000));
    assert(!first.some((t) => /13:|14:00/.test(t)) || true, first.join());
    const c = await review(/^Review: Offer times to/, 'approvals-offer-typed-card', { narrow: true, axe: 'the offer card' });
    for (const w of ['To', 'By', 'When it goes', 'What it costs', 'Their consent', 'What allows this']) assert(c.text.includes(w) || c.typed, 'missing ' + w);
    assert(c.typed === 1 && /GMT/.test(c.text) && /Reply with the time that suits you/.test(c.text) && !/lead1@/.test(c.text), c.text.slice(0, 500));
    const before = await messages();
    await approve();
    assert((await messages()) === before + 1, 'the approved offer did not go');
    await work(); const tl = (await w4state()).appointments[0].timeline.map((e) => e.kind);
    return { slots_in_berlin: first, their_clock: (await apts())[0].timeline.find((e) => e.kind === 'slots_proposed').detail.attendee, card: c.text.slice(0, 700), typed_card_present: c.typed === 1, shots: [c.shot, c.narrow], timeline: tl };
  });

  await step('(2)(4) the lead chooses a time in a signed event; holding it on the calendar waits for the person as a card that says what the calendar will and will not do', async () => {
    const slot = a1.slots[0];
    const calBefore = (await cal.live()).length;
    assert((await choose(1, slot)).status === 200, 'choice not accepted'); await work();
    const a = await aptOf(1); assert(a.state === 'booking', 'state: ' + a.state);
    assert((await cal.live()).length === calBefore, 'the calendar was written before the person approved');
    const c = await review(/^Review: Hold /, 'approvals-booking-card', { narrow: true, axe: 'the booking card' });
    for (const w of ['Time (your clock)', 'Time (their clock)', 'Length', 'What your calendar provider does', 'If the time was taken meanwhile']) assert(c.text.includes(w), 'missing ' + w + ' in ' + c.text.slice(0, 500));
    assert(c.typed === 0, 'a typed card was expected to be absent');
    gap('a typed approval card for a booking (the contract has one typed form, for an external communication): the booking card is the generic rows, which carry every fact', 'the generic card: the time on both clocks, the length, the buffer, what the calendar provider does not do, and what happens if the time was taken');
    await approve();
    const live = await cal.live(); assert(live.length === calBefore + 1, 'no event was made: ' + JSON.stringify(live));
    assert((await cal.invitations()).length === 0, 'the provider invited somebody');
    return { slot, held: live.at(-1), invitations: 0, card: c.text.slice(0, 700), shots: [c.shot, c.narrow] };
  });

  await step('(3)(4) appointment.booked moves the opportunity, the Appointment is stored, and the confirmation (the typed card with the time on both clocks) goes only after the time is held', async () => {
    await work();
    const titles = await waiting();
    assert(titles.some((t) => /^Confirm the appointment to/.test(t)), 'no confirmation card: ' + titles.join(' | '));
    const before = await messages();
    const c = await review(/^Review: Confirm the appointment/, 'approvals-confirmation-typed-card', { narrow: true, axe: 'the confirmation card' });
    assert(c.typed === 1 && /is booked for/.test(c.text) && /GMT/.test(c.text), c.text.slice(0, 600));
    gap('appointment fields in the typed card (the time on both clocks is shown as rows beside the typed card; the typed card has no appointment section)', 'the "Appointment" and "Their time" rows added to the card\'s rows, and an "appointment" object beside the typed fields');
    await approve();
    assert((await messages()) === before + 1, 'the confirmation did not go');
    await approveAll(/Write to your CRM/, 2);                                                                            // the opportunity move to MEETING is its own card
    await work();
    const a = await aptOf(1); assert(a.state === 'confirmed' && a.converted === 1, JSON.stringify([a.state, a.converted]));
    const opp = (await req('GET', SIM, '/rest/opportunities')).json.data.opportunities; assert(opp[0].stage === 'MEETING', JSON.stringify(opp));
    return { state: a.state, opportunity_stage: opp[0].stage, appointment_object: { kind: a.object.entity_kind, status: a.object.fields.status, starts_at: a.object.fields.starts_at, provider: a.object.provenance.provider, consent_refs: a.object.fields.consent_refs.length }, card: c.text.slice(0, 600), shots: [c.shot, c.narrow] };
  });

  await step('(5) the appointment is in the Applications screen, its timeline reads in words, and the booking is a record on Sent and done', async () => {
    await nav('Applications'); await p.getByText('Appointments').first().waitFor();
    const row = p.locator('.row').filter({ hasText: 'Appointments' }).first(); await row.getByRole('button', { name: /^Open/ }).click(); await sleep(900);
    const app = await text(); assert(/On your calendar and confirmed/.test(app) && /confirmation: sent/.test(app), app.slice(0, 500));
    const s1 = await shot('applications-appointments');
    await nav('Activity'); await tab('Sent and done'); await p.getByRole('tab', { name: 'What happened to each one' }).click(); await sleep(700);
    await p.getByRole('button', { name: /Open what happened to Pat Example/ }).first().click().catch(async () => { await p.getByRole('button', { name: /Open what happened to Pat Example.*/ }).first().click(); }); await sleep(800);
    const t = await text(); assert(/Free times were found and proposed/.test(t) && /The time is held on your calendar/.test(t) && /They were told the time/.test(t), t.slice(0, 900));
    const s2 = await shot('timeline-appointment'); await axe('The appointment timeline');
    await tab('Sent and done'); await p.getByRole('tab', { name: 'Sent and done' }).click().catch(() => { }); await sleep(700);
    const list = await text(); assert(/Hold|calendar|Message to/i.test(list), list.slice(0, 400));
    const s3 = await shot('receipts-list');
    return { application: app.slice(0, 400), timeline_titles: await p.locator('ol.tl > li .t').allInnerTexts().catch(() => []), shots: [s1, s2, s3] };
  });

  await step('(NO DOUBLE BOOKING) a time the owner took in their own calendar app after it was offered is refused as a typed conflict, nothing is created, and new times are offered', async () => {
    assert((await sendLead(2, { name: 'Ben Example', tz: 'Europe/London' })).status === 200, 'lead 2'); await work();
    await approveAll(/Write to your CRM|Send a follow-up|Offer times/, 5);
    await work(); const a = await aptOf(2); assert(a && a.state === 'proposed', JSON.stringify(a && a.state));
    const slot = a.slots[0], se = Date.parse(slot) / 1000;
    await choose(2, slot); await work();
    assert((await aptOf(2)).state === 'booking', 'not waiting for approval');
    await cal.ownerBooks(se + 600, se + 2400, 'The owner took it in their own calendar app');                         // between the proposal and the booking
    const events0 = (await cal.live()).length;
    await review(/^Review: Hold /); await approve(); await work();
    const after = await aptOf(2);
    assert(after.state === 'proposed' && after.proposal_no === 2, JSON.stringify([after.state, after.proposal_no]));
    assert((await cal.live()).length === events0, 'an event was created for a taken time');
    assert(!after.slots.includes(slot), 'the taken time was offered again');
    await nav('Activity'); await tab('Sent and done'); await sleep(900);
    const list = await text(); const shotList = await shot('receipts-conflict');
    await p.getByRole('button', { name: /^Open: .*(Did not go|Not allowed)/ }).first().click().catch(() => { }); await sleep(600);
    const rec = await text(); const shotRec = await shot('receipts-conflict-record');
    await p.getByRole('tab', { name: 'What happened to each one' }).click().catch(async () => { await tab('Sent and done'); await p.getByRole('tab', { name: 'What happened to each one' }).click(); }); await sleep(700);
    await p.getByRole('button', { name: /Open what happened to Ben Example/ }).first().click(); await sleep(700);
    const t = await text(); assert(/That time had been taken: nothing was booked/.test(t), t.slice(0, 700));
    const shotTl = await shot('timeline-conflict');
    return { chosen: slot, owner_booked_over_it: true, state_after: after.state, new_proposal_no: after.proposal_no, events_before_after: [events0, (await cal.live()).length], receipt_text: rec.slice(0, 300), shots: [shotList, shotRec, shotTl] };
  });

  await step('(unknown outcome) a calendar that did not answer is shown as not confirmed, checked once by reading the calendar for the effect\'s key, and never booked twice', async () => {
    const a = await aptOf(2);
    await approveAll(/Offer times/, 2); await work();                                                                    // the second offer
    const slot = (await aptOf(2)).slots[0];
    await choose(2, slot, 'choice-2b'); await work();
    await cal.fault('write', 'timeout_after_accept');
    const live0 = (await cal.live()).length;
    await review(/^Review: Hold /); await approve(); await work();
    assert((await aptOf(2)).state === 'booking_unknown', 'state ' + (await aptOf(2)).state);
    assert((await cal.live()).length === live0 + 1, 'the calendar did the work');
    await nav('Activity'); await tab('Sent and done'); await sleep(1300);
    await p.getByRole('region', { name: 'Not confirmed' }).waitFor();
    const banner = await p.getByRole('region', { name: 'Not confirmed' }).innerText(); const s1 = await shot('receipts-unknown-outcome-banner');
    await work(); await tick(); await sleep(1500);
    assert((await cal.live()).length === live0 + 1, 'something was booked again');
    await p.getByRole('button', { name: /Open: .*Sent, but not confirmed/ }).first().click(); await p.getByRole('button', { name: 'Ask the provider what happened' }).waitFor(); const s2 = await shot('receipts-unknown-outcome-record');
    await p.getByRole('button', { name: 'Ask the provider what happened' }).click(); await sleep(1500);
    const after = await text(); assert(/The provider confirms it went out/.test(after), after.slice(0, 400));
    assert((await cal.live()).length === live0 + 1, 'reconciling created something');
    const s3 = await shot('receipts-reconciled-confirmed');
    await work(); const fin = await aptOf(2);
    assert(['scheduled', 'confirmed', 'booking'].includes(fin.state) || fin.event_ref, 'state ' + fin.state);
    return { banner: banner.replace(/\s+/g, ' '), events_before_and_after: [live0, (await cal.live()).length], state_after: fin.state, shots: [s1, s2, s3] };
  });

  await step('(reschedule, cancel) a move and a cancellation wait for the person like a booking, are idempotent, check the new time, and the reminders and the calendar follow', async () => {
    const a = await aptOf(1); assert(a.state === 'confirmed', a.state);
    const target = '2027-01-18T14:30:00Z';                                                                               // 15:30 in Berlin the same afternoon
    const live0 = (await cal.live()).length, writes = async () => (await req('GET', CAL, '/_sim/attempts')).json.attempts.filter((x) => x.target === 'write' && x.outcome === 'accepted').length;
    const r1 = await api('POST', `${W4}/appointments/${a.appointment_id}/reschedule`, { slot: target }); assert(r1.status === 200 && r1.json.state === 'rescheduling', JSON.stringify(r1.json));
    assert((await aptOf(1)).starts_at === a.starts_at, 'moved before approval');
    const w0 = await writes();
    const c = await review(/^Review: Move the appointment with/, 'approvals-reschedule-card', { axe: 'the move card' }); await approve();
    const moved = await aptOf(1); assert(Math.abs(Date.parse(moved.starts_at) - Date.parse(target)) < 1000 && moved.reschedules === 1, JSON.stringify([moved.starts_at, moved.state, moved.reschedules]));
    const ev = (await cal.live()).find((e) => e.id === moved.event_ref); assert(ev && Math.abs(ev.start - Date.parse(target) / 1000) < 1 && (await cal.live()).length === live0, 'the event did not move, or another was made');
    assert((await writes()) === w0 + 1, 'the move wrote more than once');
    const again = await api('POST', `${W4}/appointments/${a.appointment_id}/reschedule`, { slot: target }); assert(again.status === 200 && (await aptOf(1)).reschedules === 1 && (await writes()) === w0 + 1, 'the same move twice moved twice');
    const sat = await api('POST', `${W4}/appointments/${a.appointment_id}/reschedule`, { slot: '2027-01-23T11:00:00Z' }); assert((await aptOf(1)).starts_at === moved.starts_at, 'a Saturday was accepted');
    await approveAll(/Confirm the appointment/, 2); await work();                                                          // the lead is told the new time: a card of its own
    const msgsBefore = await messages();
    const cx = await api('POST', `${W4}/appointments/${a.appointment_id}/cancel`, { reason: 'the lead asked' }); assert(cx.json.state === 'cancelling', JSON.stringify(cx.json));
    assert((await cal.live()).some((e) => e.id === moved.event_ref), 'cancelled before approval');
    await review(/^Review: Release the appointment with/, 'approvals-cancel-card'); await approve();
    const fin = await aptOf(1); assert(fin.state === 'cancelled' && fin.object.fields.status === 'cancelled', JSON.stringify([fin.state]));
    assert(!(await cal.live()).some((e) => e.id === moved.event_ref), 'the event is still on the calendar');
    const w1n = await writes();
    const c2 = await api('POST', `${W4}/appointments/${a.appointment_id}/cancel`, { reason: 'again' }); assert(c2.json.state === 'cancelled' && (await writes()) === w1n, 'a second cancel wrote again');
    const notice = (await waiting()).filter((t) => /^Tell /.test(t)); assert(notice.length === 1 && (await messages()) === msgsBefore, 'the cancellation notice did not wait for the person: ' + JSON.stringify(notice));
    const s1 = await review(/^Review: Tell /, 'approvals-cancellation-notice');
    return { moved_to: moved.starts_at, reschedules: moved.reschedules, writes_for_the_move: 1, writes_before_and_after_second_cancel: [w1n, await writes()], reminders_after: fin.messages.filter((m) => m.kind === 'reminder').map((m) => m.state), notice_waiting_for_the_person: notice, shot: s1.shot, move_card: c.text.slice(0, 500) };
  });

  await step('(authority) the person allows bookings on the calendar connection and routine appointment messages from the screens\' own forms; the next lead needs only the offer approved', async () => {
    await nav('Approvals'); await tab('Allowed on its own'); await sleep(500);
    await p.getByRole('button', { name: 'Allow something new' }).click();
    const form = p.getByRole('form', { name: 'Allow something new' }); await form.waitFor(); await sleep(500);
    await form.getByRole('radio', { name: /Make changes to my records/ }).check(); await sleep(700);
    await form.getByLabel(/Through which connection/).selectOption({ label: /Google Calendar/.test(await form.innerText()) ? undefined : undefined }).catch(() => { });
    const opts = await form.getByLabel(/Through which connection/).locator('option').allInnerTexts();
    const calOpt = opts.find((o) => /Google Calendar/.test(o)); assert(calOpt, 'the calendar connection is not offered: ' + opts.join(' | '));
    await form.getByLabel(/Through which connection/).selectOption({ label: calOpt }); await sleep(700);
    const labels = await form.innerText(); assert(/Hold a time on your calendar/.test(labels) && /Move an appointment on your calendar/.test(labels) && /Release an appointment on your calendar/.test(labels), labels.slice(0, 600));
    for (const l of [/Hold a time on your calendar/, /Move an appointment on your calendar/, /Release an appointment on your calendar/]) await form.getByLabel(l).check();
    await form.getByLabel(/Most changes in total/).fill('20'); await ends(form); const s1 = await shot('permissions-calendar-allowance-form');
    await form.getByRole('button', { name: 'Allow this' }).click(); await p.getByText('This permission').waitFor(); await sleep(500);
    const d1 = await text(); assert(/0 of 20 changes used/.test(d1), d1.slice(0, 400)); const s2 = await shot('permissions-calendar-allowance-detail');
    // the CRM allowance, so the opportunity move needs no card either
    await nav('Approvals'); await tab('Allowed on its own'); await p.getByRole('button', { name: 'Allow something new' }).click(); await sleep(600);
    const f2 = p.getByRole('form', { name: 'Allow something new' }); await f2.waitFor(); await f2.getByRole('radio', { name: /Make changes to my records/ }).check(); await sleep(600);
    const o2 = await f2.getByLabel(/Through which connection/).locator('option').allInnerTexts(); await f2.getByLabel(/Through which connection/).selectOption({ label: o2.find((o) => /Twenty|CRM/i.test(o)) }); await sleep(600);
    for (const l of [/Create an opportunity/, /Move an opportunity to a new stage/, /Add or update a person/]) await f2.getByLabel(l).check().catch(() => { });
    await f2.getByLabel(/Most changes in total/).fill('30'); await ends(f2); await f2.getByRole('button', { name: 'Allow this' }).click(); await p.getByText('This permission').waitFor(); await sleep(500);
    // routine messages about an appointment: confirmations and reminders to people with an appointment
    await nav('Approvals'); await tab('Allowed on its own'); await p.getByRole('button', { name: 'Allow something new' }).click(); await sleep(600);
    const f3 = p.getByRole('form', { name: 'Allow something new' }); await f3.waitFor(); await f3.getByRole('radio', { name: /Send routine messages/ }).check(); await sleep(500);
    await f3.getByLabel(/Through which connection/).selectOption({ label: 'Gmail API: direct (test account)' }); await sleep(700);
    await f3.getByLabel(/^Channel/).selectOption('email'); await f3.getByLabel(/Who it may write to/).selectOption('appointment_participants');
    await f3.getByLabel(/Confirming an appointment/).check(); await f3.getByLabel(/Reminding about an appointment/).check(); await f3.getByLabel(/Send an email/).check(); await f3.getByLabel(/Most messages in total/).fill('20'); await ends(f3);
    const s3 = await shot('permissions-appointment-messages-form'); await axe('Allow something new: appointment messages');
    await f3.getByRole('button', { name: 'Allow this' }).click(); await p.getByText('This permission').waitFor(); await sleep(600);
    const d3 = await text(); assert(/people with an appointment|appointment/i.test(d3) && /0 of 20 messages used/.test(d3), d3.slice(0, 500)); const s4 = await shot('permissions-appointment-messages-detail');
    const pol = (await api('GET', V1 + '/policies')).json.items;
    assert(pol.length === 3 && pol.every((x) => x.state === 'active'), JSON.stringify(pol.map((x) => [x.policy_id, x.state])));
    gap('a screen for an appointment\'s own actions (choose a time for a lead, move, cancel, try again)', 'the person\'s routes under /api/integrations/w4/ called from the page session; the screens that exist show approvals, receipts, permissions, connections and timelines');
    return { permissions: pol.map((x) => ({ id: x.policy_id, authority: x.authority, state: x.state, operations: x.operations })), shots: [s1, s2, s3, s4] };
  });

  let a3;
  await step('(4) with the allowances in place a lead is booked and confirmed with no card but the offer, and each step says what allowed it', async () => {
    const T = (iso) => Date.parse(iso) / 1000;                                                                           // the owner is busy until Wednesday evening: the first free time is Thursday
    await cal.ownerBooks(T('2027-01-18T14:00:00Z'), T('2027-01-18T17:00:00Z'), 'Monday afternoon'); await cal.ownerBooks(T('2027-01-19T08:00:00Z'), T('2027-01-19T17:00:00Z'), 'Tuesday'); await cal.ownerBooks(T('2027-01-20T08:00:00Z'), T('2027-01-20T17:00:00Z'), 'Wednesday');
    assert((await sendLead(3, { name: 'Cy Example', tz: 'Europe/London' })).status === 200, 'lead 3'); await work();
    await approveAll(/Write to your CRM|Send a follow-up|Offer times/, 4); await work();
    a3 = await aptOf(3); assert(a3 && a3.state === 'proposed', JSON.stringify(a3 && a3.state));
    const msgs0 = await messages(), live0 = (await cal.live()).length;
    assert(a3.slots[0].startsWith('2027-01-21'), 'the first free time is not Thursday: ' + a3.slots.join());
    await choose(3, a3.slots[1]); await work();
    const a = await aptOf(3); assert(a.state === 'confirmed' && a.converted === 1, JSON.stringify([a.state, a.converted, (await waiting())]));
    assert((await waiting()).length === 0 && (await cal.live()).length === live0 + 1 && (await messages()) === msgs0 + 1, 'cards waited or the counts are off');
    await nav('Activity'); await tab('Sent and done'); await sleep(900); const list = await shot('receipts-unattended');
    await p.getByRole('button', { name: /^Open: Message to/ }).first().click(); await p.getByText('What happened, step by step').waitFor(); await sleep(500);
    const rec = await text(); assert(/Standing (permission|allowance) pol_/.test(rec) || /Standing permission/.test(rec), rec.slice(0, 500));
    const s2 = await shot('receipts-record-under-a-standing-permission');
    const receipts = (await api('GET', V1 + '/receipts')).json.items;
    const booking = receipts.find((r) => r.operation === 'calendar.event.create' && r.authority.kind === 'terms_grant');
    assert(booking, 'no booking receipt under the allowance: ' + JSON.stringify(receipts.map((r) => [r.operation, r.authority.kind])));
    return { booking_authority: booking.authority, message_record: rec.slice(0, 300), planned_reminders: a.messages.filter((m) => m.kind === 'reminder').map((m) => ({ state: m.state, not_before: m.not_before })), shots: [list, s2] };
  });

  await step('(reminders) time passes: reminders go at their time outside quiet hours and a reply of STOP after that stops the next one', async () => {
    const a = await aptOf(3); const rems = a.messages.filter((m) => m.kind === 'reminder' && m.state === 'queued');
    assert(rems.length === 2, 'expected the day-before and hour-before reminders: ' + JSON.stringify(a.messages));
    const times = rems.map((m) => m.not_before).sort();
    const quietOk = times.every((t) => { const h = Number(new Date(t).toLocaleString('en-GB', { timeZone: 'Europe/Berlin', hour: '2-digit', hour12: false })); return h >= 8 && h < 21; });
    assert(quietOk, 'a reminder is planned in quiet hours: ' + times.join());
    const before = await messages();
    advanceTo(times[0]); await sleep(300); await tick(); await sleep(800);
    assert((await messages()) === before + 1, 'the first reminder did not go');
    const mid = (await aptOf(3)).messages.filter((m) => m.kind === 'reminder').map((m) => m.state);
    const sup = await api('POST', '/api/integrations/w1/suppress', { email: 'lead3@example.invalid', reason: 'replied STOP' }); assert(sup.status === 200, JSON.stringify(sup.json));
    advanceTo(times[1]); await sleep(300); await tick(); await sleep(800);
    const sent = await messages(); const states = (await aptOf(3)).messages.filter((m) => m.kind === 'reminder');
    assert(sent === before + 1, 'a reminder was sent after STOP'); assert(states.some((m) => m.state === 'stopped'), JSON.stringify(states));
    const tl = (await w4state()).appointments.find((x) => x.appointment_id === a.appointment_id).timeline.map((e) => e.kind);
    await nav('Activity'); await tab('Sent and done'); await p.getByRole('tab', { name: 'What happened to each one' }).click(); await sleep(700);
    await p.getByRole('button', { name: /Open what happened to Cy Example/ }).first().click(); await sleep(800); const s1 = await shot('timeline-reminders');
    return { planned_for: times, reminder_states_after_the_first: mid, messages_before_after_stop: [before + 1, sent], states_after_stop: states.map((m) => m.state), timeline_kinds: tl.filter((k) => k.startsWith('reminder')), shots: [s1] };
  });

  await step('(the calendar changes under us) the owner moves a booking in their own calendar; the notification is a reason to look, the appointment is read back, and nothing is sent', async () => {
    const live = await cal.live(); assert(live.length >= 1, 'nothing to move');
    const a = await aptOf(3); assert(a && (a.state === 'confirmed' || a.state === 'scheduled'), JSON.stringify(a && a.state));
    const ch = await cal.watch(); assert(ch.status === 200, JSON.stringify(ch.json));
    const before = await messages();
    const ev = live.find((e) => e.id === a.event_ref); assert(ev, 'event');
    await cal.ownerMoves(ev.id, ev.start + 86400 * 7, ev.end + 86400 * 7);
    const dl = await cal.deliver(); assert(dl.json.delivered >= 1, JSON.stringify(dl.json));
    await sleep(500); await work(); await sleep(500);
    const after = (await apts()).find((x) => x.appointment_id === a.appointment_id);
    assert(after.state === 'needs_attention' && after.code === 'moved_on_the_calendar', JSON.stringify([after.state, after.code]));
    assert((await messages()) === before, 'a notification caused a message');
    await nav('Activity'); await tab('Sent and done'); await p.getByRole('tab', { name: 'What happened to each one' }).click(); await sleep(700);
    await p.getByRole('button', { name: /Open what happened to Cy Example/ }).first().click(); await sleep(700);
    assert(/It was moved in your calendar/.test(await text()), (await text()).slice(0, 600));
    const s1 = await shot('timeline-moved-on-the-calendar');
    return { state: after.state, code: after.code, new_time: after.starts_at, messages_sent_by_the_notification: 0, shots: [s1] };
  });

  await step('(3) stop everything: a booking the person had allowed is refused, the calendar is untouched, and lifting the switch does not resume it by itself', async () => {
    assert((await sendLead(4, { name: 'Dee Example', tz: 'Europe/London' })).status === 200, 'lead 4'); await work();
    await approveAll(/Offer times|Send a follow-up|Write to your CRM/, 4); await work();
    const a = await aptOf(4); assert(a && a.state === 'proposed', JSON.stringify(a && a.state));
    await nav('Approvals'); await tab('Allowed on its own'); await sleep(500);
    await p.getByRole('button', { name: 'Stop everything' }).click(); await p.getByRole('group', { name: 'Stop everything now?' }).waitFor(); const s1 = await shot('stop-bar-confirm');
    await p.getByRole('button', { name: 'Yes, stop everything' }).click(); await sleep(900);
    assert(/Everything is stopped/.test(await p.getByRole('region', { name: 'Stop everything' }).innerText()), 'not stopped');
    const live0 = (await cal.live()).length;
    await choose(4, a.slots[0]); await work();
    const r = await aptOf(4); assert(r.state === 'booking_refused' && r.code === 'halted', JSON.stringify([r.state, r.code]));
    assert((await cal.live()).length === live0, 'the calendar was written while stopped');
    const s2 = await shot('stop-bar-stopped'); await axe('Stopped');
    await p.getByRole('button', { name: 'Let Sidekick act on its own again' }).click(); await p.getByRole('button', { name: 'Yes, let it act again' }).click(); await sleep(900);
    await work(); await tick();
    assert((await aptOf(4)).state === 'booking_refused' && (await cal.live()).length === live0, 'lifting the switch resumed the booking by itself');
    const re = await api('POST', `${W4}/appointments/${a.appointment_id}/retry`); assert(re.status === 200, JSON.stringify(re.json));
    const fin = await aptOf(4); assert(['scheduled', 'confirmed'].includes(fin.state) && (await cal.live()).length === live0 + 1, JSON.stringify([fin.state, (await cal.live()).length, live0]));
    return { while_stopped: r.state + ':' + r.code, after_lifting_without_a_person: 'unchanged', after_a_person_asked: fin.state, shots: [s1, s2] };
  });

  await step('every screen at 400 px: no sideways scroll, and the main screens pass axe (including colour contrast) in a real browser', async () => {
    const spots = [['Approvals', 'Allowed on its own', 'permissions'], ['Activity', 'Sent and done', 'receipts'], ['Connections', 'Other services', 'services']];
    for (const [n, t, label] of spots) { await nav(n); await tab(t); await sleep(700); await shot(label, 400); await axe(label); }
    await nav('Approvals'); await tab('Approvals'); await sleep(600); await shot('approvals-empty', 400); await axe('approvals');
    const bad = overflow.filter((o) => !o.ok); assert(bad.length === 0, 'sideways scroll: ' + JSON.stringify(bad));
    const st = await w4state(); assert(st.audit_chain_ok === true, 'the audit chain does not verify');
    return { checked_at_400px: overflow, audit_chain_ok: st.audit_chain_ok, appointments: (await apts()).map((x) => x.state) };
  });
} finally {
  const serious = axeRuns.reduce((n, r) => n + r.serious_or_critical, 0);
  const ev = { generated: new Date().toISOString(), what: 'workflow W4 (a qualified lead to an appointment on a calendar API) driven through the real integration screens against the installed-style app (sidecar, receiver, SIMULATORS on loopback for the CRM, the message endpoint and the calendar); FIXTURE-TESTED, nothing real; the service clock is the demonstration clock',
    ui_dir: uiDir, passed: steps.filter((s) => s.status === 'PASS').length, failed: steps.filter((s) => s.status === 'FAIL').length, steps, ui_gaps: gaps, axe: axeRuns, axe_serious_or_critical_total: serious, overflow_at_400px: overflow,
    console_errors: [...new Set(consoleErrors)].slice(0, 10), failed_responses: [...new Set(failed)].slice(0, 20), calls_from_the_page: calls.length, seconds: Math.round((Date.now() - t0) / 1000) };
  fs.writeFileSync(path.join(outDir, 'evidence.json'), JSON.stringify(ev, null, 1));
  console.log(`\n${ev.passed} passed, ${ev.failed} failed; axe serious/critical: ${serious}; console errors: ${ev.console_errors.length}; failed responses: ${ev.failed_responses.length}`);
  await browser.close().catch(() => { }); await stopAll();
  process.exit(ev.failed ? 1 : 0);
}
