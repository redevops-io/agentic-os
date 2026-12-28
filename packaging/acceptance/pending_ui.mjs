// What waits for the person, in a REAL browser against a REAL sidecar: the Approvals badge, the Approvals list, Today (headline and needs-action), Attention and
// Sidekick ("what needs me") must agree on how many items wait and which, and must all follow a decision made in the UI with the real button, without a restart.
//
//   node pending_ui.mjs <path to redevops-sidecar> <result.json> [<directory for screenshots and the JSON evidence>]
//   needs: playwright (or @playwright/test) resolvable from $PW_ROOT (a directory with node_modules), Chromium installed for Playwright.
//
// This run NAVIGATES into each screen before it reads it, so it only ever tests a freshly opened screen: what it proves is that every screen, once opened,
// agrees with the app about what waits, after each change, without a restart of the app. It proves nothing about a screen that is LEFT OPEN while things change;
// that is open_screens_ui.mjs, and no claim made here may be read as one. No step here waits a fixed time and then judges: each waits for a condition, with a
// stated limit, and a press or a wait that fails is a failure, not a skipped step.
//
//   AA_UI_DIR=<a built UI directory>: serve that UI instead of the one inside the sidecar (to qualify a UI change before it is pinned). The result says which
//   UI it ran against (ui: {override, assets}); a run with an override is NOT evidence about the pinned bundle.
//
// The sidecar runs in a throwaway profile. The waiting item arrives the way a real one does: the person connects an agent on the app's own screen
// (the only place that gives the permission to propose an install), and the agent proposes through the gateway with its own token. The page only
// reads, and presses the real Approve / Reject buttons.
import { createRequire } from 'node:module';
import { spawn } from 'node:child_process';
import os from 'node:os'; import fs from 'node:fs'; import path from 'node:path';
const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
let pw; try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
const { chromium } = pw;
const [side, outFile, evDir] = process.argv.slice(2);
const results = []; const evidence = [];
if (evDir) fs.mkdirSync(evDir, { recursive: true });
const whereWeWere = async (ctx_, log_) => {
  const parts = [];
  for (const [i, pg] of ctx_.pages().entries()) {
    const t = await pg.evaluate(() => (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').slice(0, 300)).catch(() => '(unreadable)');
    const root = await pg.evaluate(() => { const r = document.getElementById('root'); return r ? `root ${r.children.length} child(ren)${getComputedStyle(r).display === 'none' ? ', hidden' : ''}` : 'no #root'; }).catch(() => '');
    const served = await pg.evaluate(async () => Promise.all([...document.querySelectorAll('script[src],link[rel=stylesheet]')].map(async (e) => { const u = e.getAttribute('src') || e.getAttribute('href'); try { const r = await fetch(u); return `${u.split('/').pop()} ${r.status} ${r.headers.get('content-type')}`; } catch (x) { return `${u} ${x}`; } }))).catch(() => []);
    parts.push(`page ${i} ${String(pg.url()).replace(/#lc=\S+/g, '#lc=…')} [${root}] served: ${served.join('; ')}: ${t}`);
  }
  return '\n--- ' + parts.join('\n--- ') + '\n--- service log tail: ' + String(log_).replace(/#lc=\S+/g, '#lc=…').slice(-700);
};
const check = async (name, fn) => { const t = Date.now(); try { const d = await fn(); results.push({ name, status: 'PASS', detail: String(d ?? '').slice(0, 300), ms: Date.now() - t }); console.log('PASS  ' + name); }
  catch (e) { results.push({ name, status: 'FAIL', detail: String(e && e.message || e).slice(0, 700), ms: Date.now() - t }); console.log('FAIL  ' + name + '  | ' + String(e && e.message || e).slice(0, 400)); } };
const assert = (c, m) => { if (!c) throw new Error(m); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const home = fs.mkdtempSync(path.join(os.tmpdir(), 'aa-pendui-'));
const port = 29900 + Math.floor(Math.random() * 90);
const env = { PATH: process.env.PATH, HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'Local'), APPDATA: path.join(home, 'AppData'), XDG_STATE_HOME: path.join(home, 'state'),
  XDG_DATA_HOME: path.join(home, 'share'), TMPDIR: process.env.TMPDIR || os.tmpdir(), TEMP: process.env.TEMP || os.tmpdir(), TMP: process.env.TMP || os.tmpdir(),
  SYSTEMROOT: process.env.SYSTEMROOT || '', LANG: 'C.UTF-8', PROJECTS_PORT: String(port) };
if (process.env.PYTHONPATH) env.PYTHONPATH = process.env.PYTHONPATH;
if (process.env.AA_UI_DIR) env.PROJECTS_UI_DIR = path.resolve(process.env.AA_UI_DIR);
// an installed sidecar is one file; a source checkout is a command ("python path/sidecar_main.py"), which needs no wrapper script on any system
const launchOf = (side, args) => { const words = fs.existsSync(side) ? [side] : side.split(' '); return [words[0], [...words.slice(1), ...args]]; };
const proc = spawn(...launchOf(side, ['serve', '--exit-on-stdin-eof']), { env, stdio: ['pipe', 'pipe', 'pipe'] });
let log = ''; proc.stdout.on('data', (d) => log += d); proc.stderr.on('data', (d) => log += d);
let url; for (let i = 0; i < 120 && !url && proc.exitCode === null; i++) { await sleep(1000); const m = log.match(/https?:\/\/127\.0\.0\.1:\d+\/#lc=[A-Za-z0-9_-]+/); if (m) url = m[0]; }
const origin = url ? new URL(url).origin : '';
const browser = await chromium.launch();
const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
const p = await ctx.newPage();
const consoleErrors = [];
p.on('console', (m) => { if (m.type() === 'error') consoleErrors.push(m.text().slice(0, 200)); });
p.on('pageerror', (e) => consoleErrors.push('pageerror: ' + String(e).slice(0, 200)));
const api = (method, route, body) => p.evaluate(async ([m, r, b]) => { const x = await fetch(r, { method: m, headers: { 'content-type': 'application/json' }, body: b === undefined ? undefined : JSON.stringify(b) });
  let j = null; try { j = await x.json(); } catch { } return { status: x.status, json: j }; }, [method, route, body]);
const definition = (id, name) => ({ schema: 'aos.app-definition/v1', id, name, version: 1, summary: name + ' for the acceptance run.', capabilities: [],
  state: { collections: [{ name: 'notes', max_records: 50, fields: [{ name: 'text', type: 'text', required: true }] }] },
  views: [{ id: 'main', title: name, blocks: [{ type: 'records', collection: 'notes', columns: ['text'] }] }] });
let agent = null; let keyN = 0;
const connect = async (label) => { const r = await api('POST', '/api/local-agents', { name: label, grants: ['apps.use', 'apps.install'], days: 30 });
  assert(r.status === 200, 'connect: ' + JSON.stringify(r.json)); return { id: r.json.agent.id, token: fs.readFileSync(r.json.token_file, 'utf8').trim() }; };
const propose = async (a, id, name) => { const x = await fetch(origin + '/api/agent-gateway/capabilities/apps.request_install/invoke', { method: 'POST',
  headers: { 'content-type': 'application/json', authorization: 'Bearer ' + a.token }, body: JSON.stringify({ definition: definition(id, name), idempotency_key: 'pending-ui-' + (++keyN).toString().padStart(6, '0') }) });
  const j = await x.json(); assert(x.status === 200 && j.status === 'ok', 'propose ' + name + ': ' + JSON.stringify(j).slice(0, 300)); return j.output.request_id; };
const nav = (name) => p.locator('nav[aria-label="Primary"] button, nav[aria-label="Settings"] button').filter({ hasText: new RegExp('^\\s*[^A-Za-z]*' + name + '(?![A-Za-z])') }).first();
const SETTLE_LIMIT_MS = 30000;
// settled: the screen has drawn something that is not a loading line, and it reads the same twice in a row (polled), within the limit
const settle = async () => {
  const t0 = Date.now(); let last = null;
  while (Date.now() - t0 < SETTLE_LIMIT_MS) {
    const t = await p.evaluate(() => (document.querySelector('section.content')?.innerText || '').trim()).catch(() => '');
    if (t && !/^(today\s*)?(loading|checking the deployment)/i.test(t) && t === last) return;
    last = t; await sleep(300);                                               // the poll interval, not the condition
  }
  throw new Error(`the screen did not settle within ${SETTLE_LIMIT_MS / 1000} s: ${(last || '').replace(/\s+/g, ' ').slice(0, 200)}`);
};
// wait for the screen to say something (a pattern), within the limit; the caller's assertion reports what it said instead
const says = (re) => p.waitForFunction((src) => new RegExp(src, 'i').test(document.querySelector('section.content, main')?.innerText || ''), re.source, { timeout: SETTLE_LIMIT_MS })
  .catch(async () => { throw new Error(`the screen never said ${re}: ${(await p.locator('section.content, main').first().innerText().catch(() => '')).replace(/\s+/g, ' ').slice(0, 200)}`); });
const badge = async (name) => { const b = nav(name).locator('.badge'); return (await b.count()) ? (await b.first().innerText()).trim() : ''; };
const shot = async (label) => { if (evDir) await p.screenshot({ path: path.join(evDir, label.replace(/[^a-z0-9]+/gi, '-').toLowerCase() + '.png') }).catch(() => { }); };

// Everything the app says about what waits, read at one moment, from the screen AND from the app's own API: { api, ui }
const readAll = async (label) => {
  const A = {};
  const ap = (await api('GET', '/api/approvals')).json; A.approvals = ap.waiting.map((c) => ({ ref: c.item_id, title: c.title, dismissal: c.requires_dismissal })); A.status = ap.status;
  const td = (await api('GET', '/api/projects/main/today')).json; A.today = { headline: td.headline, needs: td.counts.needs_action };
  A.attention = ((await api('GET', '/api/projects/main/attention')).json || []).filter((a) => a.kind === 'approval').map((a) => a.id);
  A.priorities = (await api('GET', '/api/projects/main/priorities')).json.surfaced.map((s) => s.candidate_id);
  const U = {};
  U.approvalsBadge = await badge('Approvals');
  await nav('Approvals').click(); await settle();
  const rows = p.locator('section.content .row');
  U.approvalsRows = []; U.approvalsRefs = [];
  for (let i = 0; i < await rows.count(); i++) if (await rows.nth(i).getByRole('button', { name: /^Review/ }).count()) U.approvalsRows.push((await rows.nth(i).innerText()).replace(/\s+/g, ' ').trim());     // the waiting ones (Review); the decided ones below say Open
  U.approvalsText = (await p.locator('section.content').first().innerText()).replace(/\s+/g, ' ').trim().slice(0, 400);
  await shot(label + ' approvals');
  await nav('Today').click(); await settle();
  U.todayHeadline = (await p.locator('section.content h1').first().innerText()).trim();
  U.todayBadge = await badge('Today');
  U.todayItems = (await p.locator('section.content .row').allInnerTexts()).length;
  await shot(label + ' today');
  await p.evaluate(() => { location.hash = '#/attention'; }); await says(/Attention/); await settle();
  U.attentionRows = (await p.locator('section.content .card .row').allInnerTexts()).map((t) => t.replace(/\s+/g, ' ').trim());
  U.attentionHeading = (await p.locator('section.content h1').first().innerText().catch(() => '')).trim();
  await shot(label + ' attention');
  await p.getByRole('button', { name: 'Dashboards', exact: true }).first().click({ timeout: SETTLE_LIMIT_MS }); await settle();
  await p.locator('main button, section button').filter({ hasText: /^\s*Portfolio health\s*$/ }).first().click({ timeout: SETTLE_LIMIT_MS });
  await says(/waiting for a person/); await settle();
  const pt = (await p.locator('main, section.content').first().innerText().catch(() => '')).replace(/\s+/g, ' ');
  U.portfolioText = pt.slice(0, 600);
  // the summary's own words (#1163): "nothing is waiting for a person", "1 item waiting…", "2 items waiting…" ("N item(s)" before it).
  // "I cannot tell what is waiting" is no number and stays null, so it fails.
  const pm = pt.match(/(\d+) items?(?:\(s\))? waiting for a person/); U.portfolioSummary = pm ? Number(pm[1]) : /\bnothing is waiting for a person\b/.test(pt) ? 0 : null;
  const tile = pt.match(/Waiting for a person\s*(\d+)/); U.portfolioTile = tile ? Number(tile[1]) : null;
  await shot(label + ' portfolio');
  await nav('Today').click(); await settle();
  const replies = p.locator('.msg.sk'); const had = await replies.count();
  const ask = p.getByLabel('Ask Sidekick').first();
  await ask.fill('what needs me today?', { timeout: SETTLE_LIMIT_MS }); await ask.press('Enter');
  // a new reply to the question (the first opening also adds the panel's greeting), and no "still working" line
  await p.waitForFunction((n) => { const m = [...document.querySelectorAll('.msg.sk')]; const you = document.querySelectorAll('.msg.you').length; return you > 0 && m.length > Math.max(n, 1) && !document.querySelector('aside.sk [role="status"] .msg.sk'); }, had, { timeout: SETTLE_LIMIT_MS })
    .catch(() => { throw new Error(`Sidekick gave no answer within ${SETTLE_LIMIT_MS / 1000} s`); });
  U.sidekick = (await p.locator('.msg.sk').last().innerText()).replace(/\s+/g, ' ').trim();
  await shot(label + ' sidekick');
  evidence.push({ label, api: A, ui: U });
  return { A, U };
};
// wait until the screen shows n (the badge polls every 10 seconds), then read everything
const lags = [];
const until = async (n, label, tries = 22) => { let last; const t0 = Date.now(); for (let i = 0; i < tries; i++) { last = await readAll(label);
  if (last.U.approvalsBadge === (n ? String(n) : '') && last.U.approvalsRows.length === n && last.U.attentionRows.length === n && last.U.portfolioSummary === n) { lags.push({ label, seconds: Math.round((Date.now() - t0) / 100) / 10, reads: i + 1 }); return last; } await sleep(1000); } return last; };
const agree = (n, { A, U }, dismissals = 0) => {
  assert(A.approvals.length === n && A.status.state === 'ok', `API approvals ${A.approvals.length}/${A.status.state}, expected ${n}`);
  assert(U.approvalsBadge === (n ? String(n) : ''), `Approvals badge '${U.approvalsBadge}', expected ${n}`);
  assert(U.approvalsRows.length === n, `Approvals list shows ${U.approvalsRows.length} rows, expected ${n}: ${JSON.stringify(U.approvalsRows)}`);
  for (const c of A.approvals) assert(U.approvalsRows.some((r) => r.includes(c.title)), `Approvals list does not show '${c.title}'`);
  assert(A.today.needs === n, `Today needs-action ${A.today.needs}, expected ${n}`);
  assert(n ? U.todayHeadline === `${n} thing${n === 1 ? '' : 's'} ${n === 1 ? 'needs' : 'need'} your decision.` : U.todayHeadline === 'Nothing needs you right now.', `Today headline '${U.todayHeadline}'`);
  assert(JSON.stringify(A.attention.slice().sort()) === JSON.stringify(A.approvals.map((c) => c.ref).sort()), `Attention ids ${A.attention} differ from approval ids`);
  assert(JSON.stringify(A.priorities.slice().sort()) === JSON.stringify(A.approvals.map((c) => c.ref).sort()), 'priorities ids differ from approval ids');
  assert(U.portfolioSummary === n && U.portfolioTile === n, `Portfolio dashboard shows summary ${U.portfolioSummary} / tile ${U.portfolioTile}, expected ${n}: ${U.portfolioText.slice(0, 300)}`);
  if (n) { assert(U.attentionRows.length === n, `Attention view shows ${U.attentionRows.length} rows, expected ${n}: ${JSON.stringify(U.attentionRows)}`);
    for (const c of A.approvals) assert(U.attentionRows.some((r) => r.includes(c.title)), `Attention view does not show '${c.title}'`); }
  else assert(U.attentionRows.length === 0, 'Attention view shows rows with nothing waiting: ' + JSON.stringify(U.attentionRows));
  const dec = n - dismissals;
  if (!n) assert(U.sidekick.startsWith('Nothing needs you right now'), `Sidekick said '${U.sidekick.slice(0, 100)}'`);
  else assert(U.sidekick.includes((dec ? `${dec} approval${dec === 1 ? ' is' : 's are'} waiting for you.` : '') + (dec && dismissals ? ' ' : '') + (dismissals ? `${dismissals} item${dismissals === 1 ? ' needs' : 's need'} dismissal.` : '')) && !U.sidekick.includes('Nothing needs you'), `Sidekick said '${U.sidekick.slice(0, 160)}'`);
  return `badge ${U.approvalsBadge || 0} · list ${U.approvalsRows.length} · Today '${U.todayHeadline}' (${A.today.needs}) · Attention ${U.attentionRows.length} · Portfolio ${U.portfolioSummary}/${U.portfolioTile} · Sidekick '${U.sidekick.slice(0, 60)}'`;
};
const decideInUi = async (title, button) => {
  await nav('Approvals').click(); await settle();
  await p.locator('section.content .row').filter({ hasText: title }).first().getByRole('button').first().click({ timeout: SETTLE_LIMIT_MS });
  await p.locator('section.content h1').filter({ hasText: title }).first().waitFor({ timeout: 10000 }).catch(async () => { throw new Error('the detail is not for ' + title + '; the screen shows: ' + (await p.locator('section.content').first().innerText()).replace(/\s+/g, ' ').slice(0, 200)); });
  const answered = p.waitForResponse((r) => /\/api\/approvals\/.+\/decision$/.test(new URL(r.url()).pathname), { timeout: SETTLE_LIMIT_MS });
  await p.getByRole('button', { name: button, exact: true }).click({ timeout: SETTLE_LIMIT_MS }); await answered;
  await p.getByRole('button', { name: button, exact: true }).waitFor({ state: 'detached', timeout: SETTLE_LIMIT_MS })
    .catch(() => { throw new Error(`the ${button} button was still offered ${SETTLE_LIMIT_MS / 1000} s after the app answered the decision`); }); await settle();
  return (await p.locator('section.content').first().innerText()).replace(/\s+/g, ' ').slice(0, 300);
};

let ui = { override: !!process.env.AA_UI_DIR, assets: [] };
try {
  assert(url, 'the sidecar did not print its URL:\n' + log.slice(-800));
  await p.goto(url); await says(/need your decision|nothing needs you/); await settle();
  ui.assets = await p.evaluate(() => [...document.querySelectorAll('script[src],link[rel=stylesheet]')].map((e) => (e.getAttribute('src') || e.getAttribute('href') || '').split('/').pop()));
  if (process.env.AA_UI_DIR) {
    const index = fs.readFileSync(path.join(path.resolve(process.env.AA_UI_DIR), 'index.html'), 'utf8');
    assert(ui.assets.some((a) => /^index-.*\.js$/.test(a) && index.includes(a)), 'AA_UI_DIR was not what the sidecar served: ' + ui.assets);
  }
  await check('nothing waiting: the badge, the Approvals list, Today, Attention and Sidekick all say nothing waits', async () => agree(0, await readAll('0-none')));
  agent = await connect('acceptance agent');
  let r1, r2;
  await check('one waiting (an agent proposed through the gateway): every surface, opened after the proposal, shows 1, the same item', async () => {
    r1 = await propose(agent, 'visit-log', 'Visit log'); const got = await until(1, '1-one'); return agree(1, got); });
  await check('a second waiting: every surface, opened after it, shows 2, the same two', async () => { r2 = await propose(agent, 'site-notes', 'Site notes'); return agree(2, await until(2, '2-two')); });
  await check('the person REJECTS one with the real button: every surface drops to 1 without a restart, and it is the other one that remains', async () => {
    const said = await decideInUi('Install the application Visit log version 1', 'Reject'); const got = await until(1, '3-after-reject');
    assert(got.A.approvals[0].title.includes('Site notes'), 'the wrong one remained: ' + JSON.stringify(got.A.approvals)); return said + ' || ' + agree(1, got); });
  await check('the person APPROVES the other with the real button: every surface drops to 0 and the application is installed', async () => {
    await decideInUi('Install the application Site notes version 1', 'Approve'); const got = await until(0, '4-after-approve');
    const apps = (await api('GET', '/api/applications')).json.applications.map((a) => a.app_id); assert(apps.includes('site-notes') && !apps.includes('visit-log'), 'applications: ' + apps); return agree(0, got) + ' · applications: ' + apps; });
  await check('an agent that is then disconnected: its waiting proposal is dismissal-only on every surface', async () => {
    const gone = await connect('agent to disconnect'); await propose(gone, 'late-app', 'Late app');
    await until(1, '5-before-disconnect'); const rv = await api('POST', `/api/local-agents/${gone.id}/revoke`, {}); assert(rv.status === 200, 'revoke ' + rv.status);
    const got = await until(1, '5-after-disconnect'); assert(got.A.approvals[0].dismissal === true, 'not marked for dismissal'); return agree(1, got, 1); });
  await check('rejecting the dismissal-only item in the UI clears it everywhere', async () => { await decideInUi('Install the application Late app version 1', 'Reject'); return agree(0, await until(0, '6-after-dismissal')); });
  await check('no console error and no page error during the whole run', async () => { assert(consoleErrors.length === 0, consoleErrors.join('; ')); return 'none'; });
} catch (e) { results.push({ name: 'the run stopped', status: 'FAIL', detail: (String(e && e.stack || e).slice(0, 500) + await whereWeWere(ctx, log).catch(() => '')).slice(0, 1800) }); await shot('stopped'); }
await browser.close().catch(() => { });
try { proc.stdin.end(); } catch { }
await Promise.race([new Promise((r) => proc.once('exit', r)), sleep(5000)]); try { proc.kill(); } catch { }
const failed = results.filter((r) => r.status !== 'PASS');
const out = { passed: results.length - failed.length, failed: failed.length, ui, results, lags, evidence };
if (outFile) fs.writeFileSync(outFile, JSON.stringify(out, null, 1));
if (evDir) fs.writeFileSync(path.join(evDir, 'pending_ui_evidence.json'), JSON.stringify(out, null, 1));
console.log(`${out.passed} passed, ${out.failed} failed${ui.override ? ' (UI OVERRIDE: not the pinned bundle)' : ''}`);
process.exit(failed.length ? 1 : 0);
