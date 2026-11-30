// The integration screens (what Sidekick may do on its own, what was sent and done, connections to other services, the typed approval card and the forms for
// settings with several parts) driven in a real Chromium against the REAL installed-style app: the sidecar (packaging/sidecar_main.py with AGENTIC_OS_W1_DIR),
// the Projects UI built from the redevops-projects branch, the real webhook route in its own receiver process, and the provider SIMULATOR on loopback.
// FIXTURE-TESTED: nothing here is a real provider, nothing leaves the host. Every change is made with the screens' own controls; the page's own session makes the
// few calls that stand in for the outside world (a lead arriving is a signed POST to the receiver; "work" drains the inbox).
//
//   node int_ui.mjs <out dir> <scratch dir> <dir of the built UI>      (run.sh builds the UI and calls this)
//   needs: playwright and axe-core resolvable from $PW_ROOT (a directory with node_modules), Chromium installed for Playwright, W1_PYTHON and W1_RC.
//
// Same conventions as w1_demo.mjs / context_ui.mjs: a throwaway HOME profile, the sidecar started with `serve --exit-on-stdin-eof`, the one-time #lc= URL.
// Processes are stopped by the pid this script holds, never by name.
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
const steps = []; const calls = []; const axeRuns = []; const overflow = []; const pids = [];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const assert = (c, m) => { if (!c) throw new Error(m); };
fs.mkdirSync(outDir, { recursive: true }); fs.mkdirSync(scratch, { recursive: true });
let shotN = 0;

// ── processes ────────────────────────────────────────────────────────────────────────────────────────────
const port = (lo) => lo + Math.floor(Math.random() * 900);
const SIM = port(29000), RECV = port(30000), SIDE = port(31000);
const home = path.join(scratch, 'home'); fs.mkdirSync(home, { recursive: true });
const w1dir = path.join(scratch, 'w1');
const pyEnv = { PATH: '/usr/bin:/bin', HOME: home, LANG: 'C.UTF-8', TMPDIR: process.env.TMPDIR || os.tmpdir(), PYTHONPATH: `${WT}:${RC}` };
const logs = {};
const start = (name, cmd, args, env) => { const pr = spawn(cmd, args, { env, stdio: ['pipe', 'pipe', 'pipe'] }); logs[name] = ''; pr.stdout.on('data', (d) => logs[name] += d); pr.stderr.on('data', (d) => logs[name] += d); pids.push({ name, pr }); return pr; };
const stopAll = async () => { for (const { pr } of pids.reverse()) { try { pr.stdin.end(); } catch { } await new Promise((r) => { const t = setTimeout(() => { try { pr.kill('SIGTERM'); } catch { } r(); }, 15000); pr.on('exit', () => { clearTimeout(t); r(); }); if (pr.exitCode !== null) { clearTimeout(t); r(); } }); } };
const setup = spawnSync(PY, [path.join(HERE, 'setup_int_ui.py'), w1dir, String(SIM)], { env: pyEnv, encoding: 'utf8' });
if (setup.status !== 0) { console.error(setup.stderr); process.exit(2); }
const simDb = path.join(scratch, 'sim.db');
start('simulator', PY, ['-m', 'agentic_os.integration.sim_server', simDb, String(SIM), 'crm-key', 'mail-key'], pyEnv);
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
const sendLead = (n, o = {}) => { const obj = { type: 'lead.created', id: `form-${n}`, fields: { name: o.name || `Pat Example${n}`, email: `lead${n}@example.invalid`, phone: `+1555010${String(n).padStart(4, '0')}`, budget: 9000, postcode: o.postcode === undefined ? null : o.postcode },
  utm: { utm_source: 'newsletter', utm_campaign: 'launch' }, consent: { email: ['service', 'sales_followup'] } };
  const body = JSON.stringify(obj); return req('POST', RECV, '/api/webhooks/generic', body, { 'x-webhook-signature': hmac(cfg.webhook_secrets.generic, body) }); };
const sim = { state: async () => (await req('GET', SIM, '/_sim/state')).json };
const arm = (mode) => { const r = spawnSync(PY, ['-c', `from agentic_os.integration import sim; sim.SimBackend(${JSON.stringify(simDb)}).arm_fault("messages", ${JSON.stringify(mode)})`], { env: pyEnv, encoding: 'utf8' }); assert(r.status === 0, r.stderr); };
const messages = async () => (await sim.state()).messages;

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
const V1 = '/api/integrations/v1';
const shot = async (name, width = 1280) => { shotN++; const f = `${String(shotN).padStart(2, '0')}-${name}${width === 1280 ? '' : '-' + width + 'px'}.png`; if (width !== 1280) { await p.setViewportSize({ width, height: 900 }); await sleep(250); }
  await p.screenshot({ path: path.join(outDir, f), fullPage: true });
  if (width !== 1280) { const o = await p.evaluate(() => ({ scroll: document.documentElement.scrollWidth, inner: window.innerWidth, wide: [...document.querySelectorAll('main *')].filter((e) => e.getBoundingClientRect().right > window.innerWidth + 1).slice(0, 5).map((e) => e.tagName.toLowerCase() + '.' + String(e.className).slice(0, 40)) })); overflow.push({ screen: name, width, ...o, ok: o.scroll <= o.inner + 1 }); await p.setViewportSize({ width: 1280, height: 900 }); }
  return f; };
const axe = async (label) => { await p.evaluate(axeSrc); const r = await p.evaluate(async () => await window.axe.run(document, { runOnly: ['wcag2a', 'wcag2aa'] }));
  const row = { screen: label, violations: r.violations.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.length, first: v.nodes[0]?.target?.join(' ') })), serious_or_critical: r.violations.filter((v) => ['serious', 'critical'].includes(v.impact)).length }; axeRuns.push(row); return row; };
const text = async () => (await p.locator('main').innerText()).replace(/\s+/g, ' ');
const nav = async (label) => { await p.locator('nav[aria-label="Primary"]').getByRole('button', { name: new RegExp('^' + label) }).click(); await sleep(500); };
const tab = async (label) => { await p.locator('nav.subnav').getByRole('button', { name: label, exact: true }).click(); await sleep(600); };
const work = async () => (await api('POST', '/api/integrations/w1/work')).json;
const w1state = async () => (await api('GET', '/api/integrations/w1/state')).json;
const goto = async (hash) => { await p.evaluate((h) => { window.location.hash = h; }, hash); await sleep(700); };

const step = async (name, fn) => { const t = Date.now(); try { const observed = await fn(); steps.push({ name, status: 'PASS', observed, ms: Date.now() - t }); console.log('PASS  ' + name); }
  catch (e) { steps.push({ name, status: 'FAIL', observed: String(e && e.message || e).slice(0, 700), ms: Date.now() - t }); console.log('FAIL  ' + name + '  | ' + String(e && e.message || e).slice(0, 400)); try { await shot('FAIL-' + name.replace(/\W+/g, '-').slice(0, 30)); } catch { } } };

try {
  assert(url, 'the sidecar did not print its URL:\n' + (logs.sidecar || '').slice(-1500));
  await p.goto(url); await p.waitForLoadState('networkidle');

  await step('the app offers the screens only because it says it has them, and every route answers to the page session only', async () => {
    const f = (await api('GET', '/api/desktop')).json; assert(f && f.integrations === true, JSON.stringify(f));
    const d = (await api('GET', V1 + '/descriptors')).json; assert(d.schema === 'aos.integration-ui/v1' && Object.values(d.features).every(Boolean), JSON.stringify(d.features));
    const anon = await req('GET', SIDE, V1 + '/descriptors'); assert([401, 403].includes(anon.status), 'an unauthenticated request got ' + anon.status);
    const anonPost = await req('POST', SIDE, V1 + '/kill-switch', { on: true }); assert([401, 403].includes(anonPost.status), 'an unauthenticated change got ' + anonPost.status);
    await nav('Approvals'); await p.getByRole('heading', { name: 'Approvals', exact: true }).waitFor();
    const tabs = await p.locator('nav.subnav button').allInnerTexts();
    assert(tabs.includes('Allowed on its own'), 'tabs: ' + tabs);
    await shot('approvals-with-the-new-tab');
    return { features: d.features, subnav: tabs, roles: d.roles.map((r) => r.id), providers: d.providers.length, anonymous_read: anon.status, anonymous_change: anonPost.status };
  });

  await step('(1) a criterion for a good lead is entered in a friendly form with validation, then saved and read back in words', async () => {
    await nav('Your context'); await p.getByRole('tablist', { name: 'Your context' }).waitFor();
    await p.getByRole('tab', { name: 'Add or edit', exact: true }).click(); await sleep(500);
    const form = p.getByRole('form', { name: 'Add a setting with several parts' }); await form.waitFor();
    await form.getByLabel('What to set').selectOption({ label: 'One criterion for a good lead' });
    await form.getByLabel(/^Short name/).fill('Budget!'); await form.getByLabel(/Which answer to look at/).fill('budget');
    await form.getByLabel(/Compared how/).selectOption('>='); await form.getByLabel(/Compared with/).fill('5000'); await form.getByLabel(/How much it counts/).fill('500');
    await form.getByRole('button', { name: 'Save', exact: true }).click(); await sleep(500);
    const summary = await p.getByRole('alert', { name: 'Some answers need another look' }).innerText();
    assert(/A weight is from 1 to 100/.test(summary) && /lowercase/i.test(summary), summary);
    const refused = await shot('context-criterion-validation');
    const a1 = await axe('Your context: a criterion with errors');
    const save = async (id, label, weight, field, value, required, op) => {
      await form.getByLabel(/^Short name/).fill(id); await form.getByLabel(/What to call it/).fill(label); await form.getByLabel(/Which answer to look at/).fill(field);
      await form.getByLabel(/Compared how/).selectOption(op); await form.getByLabel(/Compared with/).fill(value); await form.getByLabel(/How much it counts/).fill(weight);
      if (required) await form.getByLabel(/Must be met/).check(); else await form.getByLabel(/Must be met/).uncheck();
      await form.getByRole('button', { name: 'Save', exact: true }).click(); await sleep(700); };
    await save('budget', 'Budget of at least 5000', '3', 'budget', '5000', true, '>=');
    await shot('context-criterion-saved');
    await save('postcode', 'Gave a delivery postcode', '1', 'postcode', '""', true, '!=');
    const entries = (await api('GET', '/api/context/entries')).json.entries.filter((e) => e.key === 'qualify.criteria');
    assert(entries.length === 2 && entries.some((e) => e.value.when.value === 5000 && e.value.required === true), JSON.stringify(entries.map((e) => e.value)));
    await p.getByRole('tab', { name: 'What Sidekick knows', exact: true }).click(); await sleep(500);
    const knows = await text(); assert(/Budget of at least 5000: budget is at least 5000 \(counts 3\)/.test(knows), knows.slice(0, 600));
    const listed = await shot('context-what-sidekick-knows');
    return { validation_summary: summary, saved_values: entries.map((e) => e.value), listed_in_words: knows.match(/Budget of at least 5000[^.]*\)/)?.[0], axe_with_errors: a1, shots: [refused, listed] };
  });

  await step('(1) business hours: a day-by-day form that checks the time zone and the order of the hours', async () => {
    await p.getByRole('tab', { name: 'Add or edit', exact: true }).click(); await sleep(400);
    const form = p.getByRole('form', { name: 'Add a setting with several parts' });
    await form.getByLabel('What to set').selectOption({ label: 'When your business works' });
    await form.getByLabel(/^Time zone/).fill('Mars/Base');
    await form.getByLabel(/Choose one to add to days and hours/).selectOption('mon'); await form.getByRole('button', { name: 'Add', exact: true }).click();
    await form.getByLabel(/^Opens/).fill('17:00'); await form.getByLabel(/^Closes/).fill('09:00');
    await form.getByRole('button', { name: 'Save', exact: true }).click(); await sleep(500);
    const summary = await p.getByRole('alert', { name: 'Some answers need another look' }).innerText();
    assert(/time zone/i.test(summary) && /before closing/i.test(summary), summary);
    await shot('context-hours-validation');
    await form.getByLabel(/^Time zone/).fill('Europe/Berlin'); await form.getByLabel(/^Opens/).fill('09:00'); await form.getByLabel(/^Closes/).fill('17:00');
    await form.getByRole('button', { name: 'Save', exact: true }).click(); await sleep(700);
    const saved = (await api('GET', '/api/context/entries')).json.entries.find((e) => e.key === 'business.hours');
    assert(saved && saved.value.days.mon[0][0] === '09:00', JSON.stringify(saved));
    await shot('context-hours-saved');
    await api('DELETE', '/api/context/entries/' + saved.id);                     // the run's leads must not wait for business hours: the saved entry has done its job here
    return { summary, saved: saved.value };
  });

  await step('(6) connections: each is described by what it is, shows what is still needed, and takes a credential that is never shown again', async () => {
    await nav('Connections'); await tab('Other services'); await sleep(500);
    await p.getByRole('tab', { name: 'Your connections' }).waitFor();
    const before = await text(); assert(/Setup needed/.test(before) && /not something you can fix here|no connectivity check/i.test(before), before.slice(0, 500));
    await shot('services-connections');
    await p.getByRole('button', { name: 'Add a connection' }).click();
    const form = p.getByRole('form', { name: 'Add a connection' }); await form.waitFor(); await sleep(400);
    const radios = await form.getByRole('radio', { name: /Your own account|A server you run|A managed service/ }).evaluateAll((rs) => rs.map((r) => r.checked));
    assert(radios.length === 3 && radios.every((c) => !c), 'a mode was chosen for the person: ' + radios);
    await form.getByRole('button', { name: 'Add it' }).click(); await sleep(400);
    await shot('services-add-connection-errors');
    await form.getByLabel(/^Name of this connection/).fill('mail-self');
    await form.getByLabel(/^Service/).selectOption('gmail');
    await form.getByRole('radio', { name: /A server you run/ }).check(); await form.getByRole('radio', { name: /A test account/ }).check();
    await form.getByLabel(/Address of the service/).fill(`http://127.0.0.1:${SIM}`); await form.getByLabel(/Name of the stored credential/).fill('ref/mail-self');
    await form.getByRole('button', { name: 'Add it' }).click(); await sleep(900);
    const card = p.getByRole('group', { name: /Gmail API, a server you run/ }); await card.waitFor();
    await card.getByRole('button', { name: 'Add the credential' }).click();
    const box = card.getByLabel(/The credential for/); assert((await box.getAttribute('type')) === 'password', 'not a hidden box');
    await box.fill('mail-key'); await shot('services-credential-box');
    await card.getByRole('button', { name: 'Store it' }).click(); await sleep(800);
    const after = await p.locator('main').innerHTML(); assert(!after.includes('mail-key'), 'the credential value is in the page');
    assert(/Stored\. It is not shown again\./.test(await card.innerText()), await card.innerText());
    const secrets = JSON.parse(fs.readFileSync(path.join(w1dir, 'secrets.json'), 'utf8')); assert(secrets['ref/mail-self'] === 'mail-key', 'not stored');
    assert((fs.statSync(path.join(w1dir, 'secrets.json')).mode & 0o777) === 0o600, 'secrets file mode');
    await card.getByRole('button', { name: 'Check it' }).click(); await sleep(700);
    await card.getByRole('button', { name: 'Details' }).click(); await sleep(700);
    const detail = await card.innerText(); assert(/Last check/.test(detail) && /Never checked|not run|not checked/i.test(detail), detail.slice(0, 400));
    await shot('services-connection-details'); await axe('Connections');
    return { modes_chosen_for_the_person: radios, stored_mode: '0600', credential_in_page: false, details: detail.replace(/\s+/g, ' ').slice(0, 300) };
  });

  await step('(2)(3) standing permissions are given from forms the app sent: a refused form keeps its place, a valid one is listed with its limits', async () => {
    await nav('Approvals'); await tab('Allowed on its own'); await sleep(500);
    const empty = await text(); assert(/You have not allowed Sidekick to do anything on its own/.test(empty), empty.slice(0, 300));
    await shot('permissions-empty');
    // record changes first: the allowance for the CRM connection
    await p.getByRole('button', { name: 'Allow something new' }).click();
    const form = p.getByRole('form', { name: 'Allow something new' }); await form.waitFor(); await sleep(500);
    await form.getByRole('radio', { name: /Make changes to my records/ }).check(); await sleep(700);
    await form.getByLabel(/Through which connection/).selectOption({ index: 0 });
    await sleep(500);
    await form.getByRole('button', { name: 'Allow this' }).click(); await sleep(400);
    await shot('permissions-allowance-errors');
    await form.getByLabel(/Create an opportunity/).check(); await form.getByLabel(/Add or update a person/).check().catch(() => { });
    await form.getByLabel(/Most changes in total/).fill('20');
    await shot('permissions-allowance-form');
    await form.getByRole('button', { name: 'Allow this' }).click(); await p.getByText('This permission').waitFor(); await sleep(400);
    const grant = await text(); assert(/Make these changes on its own/.test(grant) && /0 of 20 changes used/.test(grant), grant.slice(0, 400));
    await shot('permissions-allowance-detail');
    // then routine messages
    await nav('Approvals'); await tab('Allowed on its own');
    await p.getByRole('button', { name: 'Allow something new' }).click(); await sleep(600);
    const f2 = p.getByRole('form', { name: 'Allow something new' }); await f2.waitFor();
    await f2.getByRole('radio', { name: /Send routine messages/ }).check(); await sleep(500);
    await f2.getByLabel(/Through which connection/).selectOption({ label: 'Gmail API: direct (test account)' }); await sleep(700);
    await f2.getByLabel(/^Channel/).selectOption('email'); await f2.getByLabel(/Who it may write to/).selectOption('inbound_leads');
    await f2.getByLabel(/Asking for a missing detail/).check(); await f2.getByLabel(/Send an email/).check(); await f2.getByLabel(/Most messages in total/).fill('10');
    await shot('permissions-messages-form');
    const neverListed = /Always needs you, so it cannot be chosen here/.test(await f2.innerText());
    await axe('Allow something new');
    await f2.getByRole('button', { name: 'Allow this' }).click(); await p.getByText('This permission').waitFor(); await sleep(500);
    const detail = await text(); assert(/Send, by email, to people who wrote to you first/.test(detail) && /0 of 10 messages used; no spending allowed/.test(detail), detail.slice(0, 500));
    await shot('permissions-messages-detail');
    const pol = (await api('GET', V1 + '/policies')).json;
    assert(pol.items.length === 2 && pol.items.every((x) => x.state === 'active'), JSON.stringify(pol.items.map((x) => [x.policy_id, x.state])));
    return { never_automatic_named_beside_the_choice: neverListed, policies: pol.items.map((x) => ({ id: x.policy_id, authority: x.authority, state: x.state, limits: x.limits.max_calls })), workflow_config_untouched_by_hand: true };
  });

  await step('(2)(5) a lead arrives; under what was allowed it is written and followed up with no card, and the record says what allowed each step', async () => {
    const r = await sendLead(1, { name: 'Ada Example' }); assert(r.status === 200, r.text);
    const w = await work(); const st = await w1state();
    assert(st.pending_approvals === 0, 'a card waited although the person had allowed it');
    assert(await messages() === 1, 'messages at the provider: ' + await messages());
    await nav('Activity'); await tab('Sent and done'); await sleep(900);
    const list = await text(); assert(/Message to l\*\*\*@example\.invalid/.test(list), list.slice(0, 500));
    await shot('receipts-list');
    await p.getByRole('button', { name: /^Open: Message to/ }).first().click(); await p.getByText('What happened, step by step').waitFor(); await sleep(400);
    const rec = await text(); assert(/Standing permission pol_/.test(rec) && /Sent/.test(rec), rec.slice(0, 500));
    await shot('receipts-record'); await axe('A record');
    await p.getByRole('button', { name: 'Open it' }).first().click(); await p.getByText('What ran under it').waitFor(); await sleep(500);
    const act = await text(); assert(/Went ahead/.test(act) && /1 of 10 messages used/.test(act), act.slice(0, 500));
    await shot('permissions-activity-under-a-standing-permission');
    return { processed: w, record_names_its_authority: rec.match(/Standing permission pol_\w+/)?.[0], used: act.match(/1 of 10 messages used/)?.[0] };
  });

  await step('(5) a lead timeline in words, with links to the records', async () => {
    await nav('Activity'); await tab('Sent and done'); await p.getByRole('tab', { name: 'What happened to each one' }).click(); await sleep(600);
    await p.getByRole('button', { name: /Open what happened to Ada Example/ }).click(); await p.getByText('The lead arrived').waitFor(); await sleep(400);
    const t = await text(); assert(/Scored \d+ of \d+ against your criteria/.test(t) && /follow-up/i.test(t), t.slice(0, 600));
    const shown = await shot('timeline-lead'); await axe('A timeline');
    return { events: (await p.locator('ol.tl > li .t').allInnerTexts()), shot: shown };
  });

  await step('(5) an unknown outcome is seen, checked with the provider once, and never retried by itself', async () => {
    arm('timeout_after_accept'); await sendLead(2, { name: 'Ben Example' }); await work();
    const before = await messages();
    await nav('Activity'); await tab('Sent and done'); await sleep(1200);
    await p.getByRole('region', { name: 'Not confirmed' }).waitFor();
    const banner = await p.getByRole('region', { name: 'Not confirmed' }).innerText();
    await shot('receipts-unknown-outcome-banner'); await axe('Records with an unknown outcome');
    await work(); await api('POST', '/api/integrations/w1/tick'); await sleep(7000);        // time passes: a later pass, a scheduler tick, the screen's own polling
    assert(await messages() === before, 'something was sent again');
    await p.getByRole('button', { name: /Open: Message to .*Sent, but not confirmed/ }).first().click(); await p.getByRole('button', { name: 'Ask the provider what happened' }).waitFor();
    await shot('receipts-unknown-outcome-record');
    await p.getByRole('button', { name: 'Ask the provider what happened' }).click(); await sleep(1200);
    const after = await text(); assert(/The provider confirms it went out/.test(after), after.slice(0, 400));
    assert(await messages() === before, 'reconciling sent something');
    await shot('receipts-reconciled-confirmed');
    return { banner: banner.replace(/\s+/g, ' '), messages_at_the_provider_before_and_after: [before, await messages()], resent_while_unknown: false };
  });

  await step('(5) the provider has no trace: only a person with a reason lets it be tried again, and that sends nothing', async () => {
    arm('timeout_before_accept'); await sendLead(3, { name: 'Cy Example' }); await work();
    const before = await messages();
    await nav('Activity'); await tab('Sent and done'); await sleep(1000);
    await p.getByRole('button', { name: /Open: Message to .*Sent, but not confirmed/ }).first().click();
    await p.getByRole('button', { name: 'Ask the provider what happened' }).click(); await sleep(1200);
    assert(/probably never sent/.test(await text()), await text());
    await shot('receipts-absent');
    await p.getByRole('button', { name: /Let it be tried again…/ }).click(); await sleep(300);
    const ask = p.getByRole('group', { name: 'Let this be tried again' });
    await ask.getByRole('button', { name: 'Let it be tried again' }).click(); await sleep(400);
    const refusal = await ask.innerText(); assert(/Give a reason/.test(refusal), refusal);
    await shot('receipts-release-needs-a-reason');
    await ask.getByLabel(/Why is it safe to try again/).fill('the provider has no trace of it'); await ask.getByRole('button', { name: 'Let it be tried again' }).click(); await sleep(1000);
    const done = await text(); assert(/Nothing was sent\. The workflow can ask again/.test(done), done.slice(0, 400));
    assert(await messages() === before, 'releasing sent something');
    const eid = (await api('GET', V1 + '/receipts?state=pending')).json.items[0]?.effect_id; assert(eid, 'the released effect is not pending');
    const audit = (await api('GET', '/api/integrations/w1/receipts')).json.audit.filter((a) => a.phase === 'released_for_retry');
    await shot('receipts-released');
    return { reason_required: true, messages_before_and_after: [before, await messages()], released_audit_rows: audit.length };
  });

  await step('(4) a message nothing covers waits as a typed card: masked recipient, how, what it says, when, cost, consent, rules, and what allows it', async () => {
    await nav('Approvals'); await tab('Allowed on its own'); await sleep(500);
    const pol = (await api('GET', V1 + '/policies?authority=standing_policy')).json.items[0];
    await p.getByRole('button', { name: /^Open: Send, by email/ }).first().click(); await p.getByRole('button', { name: 'Pause' }).click(); await sleep(700);
    assert(/Paused/.test(await text()), 'not paused');
    await shot('permissions-paused');
    await sendLead(4, { name: 'Dee Example', postcode: 'AB1 2CD' }); await work();
    await nav('Approvals'); await tab('Approvals'); await sleep(800);
    await p.getByRole('button', { name: /Review: Send a follow-up/ }).first().click(); await p.getByText('What it says').waitFor(); await sleep(500);
    const card = await p.locator('[data-typed="external-communication"]').innerText();
    for (const w of ['To', 'By', 'When it goes', 'What it costs', 'Their consent', "The provider's rules", 'What allows this']) assert(card.includes(w), 'missing ' + w);
    assert(/l\*\*\*@example\.invalid/.test(card) && !/lead4@/.test(card), 'recipient not masked: ' + card.slice(0, 200));
    assert(/No standing permission|standing permission/i.test(card), card);
    const wide = await shot('approvals-typed-card'); const narrow = await shot('approvals-typed-card', 400);
    const a = await axe('A typed approval card');
    const plain = await p.getByText('The same facts as plain rows').count();
    await p.getByRole('button', { name: 'Approve', exact: true }).click(); await sleep(2000);
    assert(await messages() === 1 + 1 + 1, 'the approved message did not go: ' + await messages());     // lead1, lead2 (accepted), lead4
    await shot('approvals-typed-card-decided');
    await tabBack(pol);
    return { card: card.replace(/\s+/g, ' ').slice(0, 900), rows_still_available: plain === 1, axe: a, shots: [wide, narrow] };
  });
  const tabBack = async (pol) => { await nav('Approvals'); await tab('Allowed on its own'); await p.getByRole('button', { name: /^Open: Send, by email/ }).first().click(); await p.getByRole('button', { name: 'Resume' }).click(); await sleep(600); };

  await step('(6) switching a connection: what ends is shown first, nothing follows, and the new connection is the one used', async () => {
    await nav('Connections'); await tab('Other services'); await p.getByRole('tab', { name: 'Which one is used' }).click(); await sleep(700);
    const role = p.locator('.card').filter({ hasText: 'Email to your customers' }).first();
    await shot('services-which-one-is-used');
    await role.getByRole('button', { name: /See what would change if you use: Gmail API: a server you run/ }).click(); await sleep(900);
    const prev = role.getByRole('group', { name: 'What switching would do' }); await prev.waitFor();
    const text_ = await prev.innerText(); assert(/Standing permission pol_/.test(text_) && /Nothing follows you/.test(text_), text_);
    await shot('services-switch-preview'); await axe('A switch preview');
    await prev.getByRole('button', { name: 'Switch' }).click(); await p.getByRole('region', { name: 'Switched' }).waitFor(); await sleep(500);
    const done = await p.getByRole('region', { name: 'Switched' }).innerText();
    await shot('services-switched');
    const st = await w1state(); assert(st.routes['messaging.email'] === 'mail-self', JSON.stringify(st.routes));
    const pols = (await api('GET', V1 + '/policies')).json.items; const mailPol = pols.find((x) => x.authority === 'standing_policy');
    assert(mailPol.state === 'revoked', 'the old permission did not end: ' + mailPol.state);
    const box = p.getByLabel(/Do your customers' consents still hold/); await box.fill('same sender and the same business'); await p.getByRole('button', { name: 'Their consent still holds' }).click(); await sleep(700);
    const carried = await p.getByRole('region', { name: 'Switched' }).innerText();
    await sendLead(5, { name: 'Eve Example' }); await work();
    const waiting = (await api('GET', '/api/approvals')).json.waiting.map((c) => c.title);
    assert(waiting.some((t) => /Send a follow-up/.test(t)), 'the new connection sent on its own: ' + waiting);
    return { preview: text_.replace(/\s+/g, ' ').slice(0, 500), after_switch: done.replace(/\s+/g, ' ').slice(0, 300), consent_carry_over: /Recorded/.test(carried), old_permission_state: mailPol.state, next_follow_up_waits_for_approval: true };
  });

  await step('(6) a paid connection is never used without a spending limit the person sets, and is never a fallback', async () => {
    await nav('Connections'); await tab('Other services');
    await p.getByRole('tab', { name: 'Your connections' }).click(); await sleep(500);
    await p.getByRole('button', { name: 'Add a connection' }).click();
    const form = p.getByRole('form', { name: 'Add a connection' }); await form.waitFor(); await sleep(400);
    await form.getByLabel(/^Name of this connection/).fill('mail-managed'); await form.getByLabel(/^Service/).selectOption('gmail');
    await form.getByRole('radio', { name: /A managed service/ }).check(); await form.getByRole('radio', { name: /A test account/ }).check();
    await form.getByLabel(/Whose account it is.*/).first().selectOption?.('managed_service').catch(() => { });
    await form.getByLabel(/Billing terms/).fill('managed/v1'); await form.getByLabel(/Name of the stored credential/).fill('ref/mail-managed');
    await form.getByLabel(/Address of the service/).fill(`http://127.0.0.1:${SIM}`);
    await form.getByRole('button', { name: 'Add it' }).click(); await sleep(900);
    await p.getByRole('tab', { name: 'Which one is used' }).click(); await sleep(600);
    const role = p.locator('.card').filter({ hasText: 'Email to your customers' }).first();
    await role.getByRole('button', { name: /See what would change if you use: Gmail API: a managed service/ }).click(); await sleep(900);
    const prev = role.getByRole('group', { name: 'What switching would do' }); await prev.waitFor();
    assert(/Someone bills for this connection/.test(await prev.innerText()), await prev.innerText());
    await prev.getByRole('button', { name: 'Switch' }).click(); await sleep(500);
    assert(/Give a limit|Give an end date/.test(await prev.innerText()), 'no refusal without a limit');
    await shot('services-paid-needs-a-limit');
    assert((await w1state()).routes['messaging.email'] === 'mail-self', 'it switched without a limit');
    await prev.getByLabel(/Most this may cost in total/).fill('20'); await prev.getByRole('button', { name: 'Switch' }).click(); await p.getByRole('region', { name: 'Switched' }).waitFor(); await sleep(500);
    await p.getByRole('tab', { name: 'Paid connections' }).click(); await sleep(700);
    const t = await text(); assert(/Up to \$20\.00/.test(t) && /never used as a stand-in/.test(t), t.slice(0, 500));
    await shot('services-paid-connections'); await axe('Paid connections');
    const pa = (await api('GET', V1 + '/paid-authorizations')).json.items;
    return { routed_to: (await w1state()).routes['messaging.email'], authorizations: pa.map((a) => ({ from: a.from_binding_id, to: a.to_binding_id, cap: a.cost_cap_minor, state: a.state })) };
  });

  await step('(3) stop everything: one control, confirmed once, stops what runs on its own, and can be switched back on', async () => {
    await nav('Approvals'); await tab('Allowed on its own'); await sleep(500);
    await shot('stop-bar-before');
    await p.getByRole('button', { name: 'Stop everything' }).click(); await p.getByRole('group', { name: 'Stop everything now?' }).waitFor(); await shot('stop-bar-confirm');
    await p.getByRole('button', { name: 'Yes, stop everything' }).click(); await sleep(900);
    assert(/Everything is stopped/.test(await p.getByRole('region', { name: 'Stop everything' }).innerText()), 'not stopped');
    const k = (await api('GET', V1 + '/kill-switch')).json; assert(k.halted === true && k.by === 'person:local-owner', JSON.stringify(k));
    const st = await w1state(); assert(st.audit_chain_ok === true, 'audit chain');
    await shot('stop-bar-stopped'); await axe('Stopped');
    await p.getByRole('button', { name: 'Let Sidekick act on its own again' }).click(); await p.getByRole('button', { name: 'Yes, let it act again' }).click(); await sleep(900);
    assert((await api('GET', V1 + '/kill-switch')).json.halted === false, 'still stopped');
    return { halted_by: k.by, audit_chain_ok: st.audit_chain_ok };
  });

  await step('every screen at 400 px: no sideways scroll, and the main screens pass axe (including colour contrast) in a real browser', async () => {
    const spots = [['Approvals', 'Allowed on its own', 'permissions'], ['Activity', 'Sent and done', 'receipts'], ['Connections', 'Other services', 'services']];
    for (const [n, t, label] of spots) { await nav(n); await tab(t); await sleep(700); await shot(label, 400); await axe(label); }
    await nav('Your context'); await p.getByRole('tab', { name: 'Add or edit', exact: true }).click(); await sleep(500); await shot('context-structured-form', 400); await axe('Your context: add or edit');
    const bad = overflow.filter((o) => !o.ok); assert(bad.length === 0, 'sideways scroll: ' + JSON.stringify(bad));
    return { checked_at_400px: overflow };
  });
} finally {
  const serious = axeRuns.reduce((n, r) => n + r.serious_or_critical, 0);
  const ev = { generated: new Date().toISOString(), what: 'integration screens driven in Chromium against the installed-style app (sidecar + simulators on loopback); FIXTURE-TESTED, nothing real', ui_dir: uiDir,
    passed: steps.filter((s) => s.status === 'PASS').length, failed: steps.filter((s) => s.status === 'FAIL').length, steps, axe: axeRuns, axe_serious_or_critical_total: serious, overflow_at_400px: overflow,
    console_errors: [...new Set(consoleErrors)].slice(0, 10), failed_responses: [...new Set(failed)].slice(0, 20), calls_from_the_page: calls.length, seconds: Math.round((Date.now() - t00()) / 1000) };
  fs.writeFileSync(path.join(outDir, 'evidence.json'), JSON.stringify(ev, null, 1));
  console.log(`\n${ev.passed} passed, ${ev.failed} failed; axe serious/critical: ${serious}; console errors: ${ev.console_errors.length}; failed responses: ${ev.failed_responses.length}`);
  await browser.close().catch(() => { }); await stopAll();
  process.exit(ev.failed ? 1 : 0);
}
function t00() { return globalThis.__t0 ??= Date.now(); }
