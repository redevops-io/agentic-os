// What a person sees when an approval record is damaged WHILE the app is open, in a REAL browser against a REAL sidecar (agentic-os #985 is what notices the damage):
//
//   node approval_records_ui.mjs <path to redevops-sidecar | "python packaging/sidecar_main.py"> <result.json> [<directory for screenshots and evidence>]
//   needs: playwright resolvable from $PW_ROOT, Chromium. Optional: AA_UI_DIR=<a built UI> serves that UI instead of the one inside the sidecar (the result says so:
//   ui.override = true, and such a run is not evidence about the pinned bundle). AA_BROWSER=webkit|chromium.
//
// The damage is real files of a throwaway profile (a ledger cut short; a ledger deleted, with and without its checkpoint; a flipped byte in it; a record that is no database), made by this script while
// the pages are open and put back afterwards, and the answers are the app's own: a stale or unavailable list with its own sentence naming the file, a decision refused
// with a sentence of its own (503), a bare 500. The screens are never reloaded to see them: only time passes. No step waits a fixed time and then judges.
//
// What it requires, each stated as one check below: the sentence the app wrote (`status.cannot_tell`) is shown as written; a list that is out of date says so and lets
// nothing be approved or rejected, and neither does the detail (which the app still answers with decisions); a refused decision shows its sentence as written and keeps
// the item; a bare 500 on a decision says it was not confirmed and never that it is done, and the screen reads again; a deleted ledger is said the same way as a cut one,
// a decision and a new proposal are refused and neither the ledger nor its checkpoint is made again; an open detail stops offering Approve once its agent is disconnected.
import { createRequire } from 'node:module';
import { spawn } from 'node:child_process';
import os from 'node:os'; import fs from 'node:fs'; import path from 'node:path';
const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
let pw; try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
const BROWSER = process.env.AA_BROWSER === 'webkit' ? 'webkit' : 'chromium';
const engine = pw[BROWSER];
const [sideArg, outFile, evDir] = process.argv.slice(2);
const results = []; const lags = [];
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
const nap = (ms) => new Promise((r) => setTimeout(r, ms));
const BOUND_MS = 10_000;                       // the promise: a change in what the app can say shows within 10 s while the window is visible
const until = async (cond, limit = BOUND_MS + 5_000, every = 100) => { const end = Date.now() + limit; for (;;) { if (await cond().catch(() => false)) return true; if (Date.now() > end) return false; await nap(every); } };

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'aa-records-'));
const port = 29700 + Math.floor(Math.random() * 90);
const env = { PATH: process.env.PATH, HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'Local'), APPDATA: path.join(home, 'AppData'), XDG_STATE_HOME: path.join(home, 'state'),
  XDG_DATA_HOME: path.join(home, 'share'), TMPDIR: process.env.TMPDIR || os.tmpdir(), TEMP: process.env.TEMP || os.tmpdir(), TMP: process.env.TMP || os.tmpdir(),
  SYSTEMROOT: process.env.SYSTEMROOT || '', LANG: 'C.UTF-8', PROJECTS_PORT: String(port) };
if (process.env.PYTHONPATH) env.PYTHONPATH = process.env.PYTHONPATH;
if (process.env.AA_UI_DIR) env.PROJECTS_UI_DIR = path.resolve(process.env.AA_UI_DIR);
// an installed sidecar is one file; a source checkout is a command ("python path/sidecar_main.py"), which needs no wrapper script on any system
const launchOf = (side, args) => { const words = fs.existsSync(side) ? [side] : side.split(' '); return [words[0], [...words.slice(1), ...args]]; };
const proc = spawn(...launchOf(sideArg, ['serve', '--exit-on-stdin-eof']), { env, stdio: ['pipe', 'pipe', 'pipe'] });
let log = ''; proc.stdout.on('data', (d) => log += d); proc.stderr.on('data', (d) => log += d);
let url; for (let i = 0; i < 120 && !url && proc.exitCode === null; i++) { await nap(1000); const m = log.match(/https?:\/\/127\.0\.0\.1:\d+\/#lc=[A-Za-z0-9_-]+/); if (m) url = m[0]; }
const origin = url ? new URL(url).origin : '';
const browser = await engine.launch();
const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
const pageErrors = [];
const open = async () => { const pg = await ctx.newPage(); pg.on('pageerror', (e) => pageErrors.push(String(e).slice(0, 200))); return pg; };
const p = await open();
const api = (page, method, route, body) => page.evaluate(async ([m, r, b]) => { const x = await fetch(r, { method: m, headers: { 'content-type': 'application/json' }, body: b === undefined ? undefined : JSON.stringify(b) });
  let j = null; try { j = await x.json(); } catch { } return { status: x.status, json: j }; }, [method, route, body]);
const shot = async (page, label) => { if (evDir) await page.screenshot({ path: path.join(evDir, label.replace(/[^a-z0-9]+/gi, '-').toLowerCase() + '.png') }).catch(() => { }); };
const content = (page) => page.locator('section.content').first();
const text = async (page) => ((await content(page).innerText({ timeout: 3000 }).catch(() => '')) || '').replace(/\s+/g, ' ').trim();
const buttons = async (page) => (await page.locator('section.content button').allInnerTexts()).map((t) => t.trim());
const badge = async (page, name) => { const b = page.locator('nav[aria-label="Primary"] button').filter({ hasText: new RegExp('^\\s*[^A-Za-z]*' + name + '(?![A-Za-z])') }).first().locator('.badge'); return (await b.count()) ? (await b.first().innerText()).trim() : ''; };
const NO_DECISION = (b) => !b.some((t) => /^(Approve|Reject|Execute)$/.test(t));

// ── the files of the throwaway profile ───────────────────────────────────────────────────────────────────────────────────────
const find = (name) => { const hits = []; const walk = (d) => { for (const e of fs.readdirSync(d, { withFileTypes: true })) { const f = path.join(d, e.name); if (e.isDirectory()) walk(f); else if (e.name === name) hits.push(f); } }; walk(home); assert(hits.length === 1, `expected one ${name} under the profile, found ${hits.length}`); return hits[0]; };
// The damage is made IN PLACE, with the service holding the files open (a rename or a rewrite from scratch is refused on Windows, which is also why the app's own tests
// cannot delete them there). Each returns the function that puts the bytes back.
const patchAt = (file, at, bytes) => { const fd = fs.openSync(file, 'r+'); try { const old = Buffer.alloc(bytes.length); fs.readSync(fd, old, 0, bytes.length, at); fs.writeSync(fd, bytes, 0, bytes.length, at); return () => { const w = fs.openSync(file, 'r+'); try { fs.writeSync(w, old, 0, old.length, at); } finally { fs.closeSync(w); } }; } finally { fs.closeSync(fd); } };
const damage = {
  cutLedger() { const f = find('events.jsonl'); const raw = fs.readFileSync(f); const fd = fs.openSync(f, 'r+'); try { fs.ftruncateSync(fd, raw.length >> 1); } finally { fs.closeSync(fd); }
    return () => { const w = fs.openSync(f, 'r+'); try { fs.writeSync(w, raw, 0, raw.length, 0); } finally { fs.closeSync(w); } }; },
  flipLedger() { const f = find('events.jsonl'); const at = fs.statSync(f).size >> 1; const one = Buffer.alloc(1); const fd = fs.openSync(f, 'r'); fs.readSync(fd, one, 0, 1, at); fs.closeSync(fd); return patchAt(f, at, Buffer.from([(one[0] + 1) % 256])); },
  breakRequests() { const f = find('requests.sqlite'); return patchAt(f, 0, Buffer.alloc(100)); },
  // The ledger DELETED (with its checkpoint too, when ``alsoCheckpoint``). The service opens the ledger only while it reads or appends, so a delete that Windows
  // refuses for that moment is tried again for a few seconds; one that never succeeds fails the check (it is never skipped). Put back as the same bytes.
  async deleteLedger(alsoCheckpoint) {
    const f = find('events.jsonl'); const files = alsoCheckpoint ? [f, f + '.anchor'] : [f];
    for (const x of files) assert(fs.existsSync(x), path.basename(x) + ' is not in the profile: the check would prove nothing');
    const saved = files.map((x) => [x, fs.readFileSync(x)]);
    const put = () => { for (const [x, raw] of saved) fs.writeFileSync(x, raw); };
    for (const [x] of saved) {
      for (let i = 0; ; i++) { try { fs.unlinkSync(x); break; } catch (e) { if (!['EBUSY', 'EPERM', 'EACCES'].includes(e.code) || i >= 50) { put(); throw new Error(`could not delete ${path.basename(x)}: ${e.code}`); } await nap(100); } }
    }
    return put;
  },
};
// Which of the deleted files exist again: none may, while the ledger is gone (an empty ledger made in its place would let a request that waits, or one that was
// rejected, be decided anew).
const madeAgain = (files) => files.filter((x) => fs.existsSync(x)).map((x) => path.basename(x));
const definition = (id, name) => ({ schema: 'aos.app-definition/v1', id, name, version: 1, summary: name + ' for the acceptance run.', capabilities: [],
  state: { collections: [{ name: 'notes', max_records: 50, fields: [{ name: 'text', type: 'text', required: true }] }] },
  views: [{ id: 'main', title: name, blocks: [{ type: 'records', collection: 'notes', columns: ['text'] }] }] });
let agent = null; let keyN = 0;
const connect = async (label) => { const r = await api(p, 'POST', '/api/local-agents', { name: label, grants: ['apps.use', 'apps.install'], days: 30 });
  assert(r.status === 200, 'connect: ' + JSON.stringify(r.json)); return { id: r.json.agent.id, token: fs.readFileSync(r.json.token_file, 'utf8').trim() }; };
const propose = async (a, id, name) => { const x = await fetch(origin + '/api/agent-gateway/capabilities/apps.request_install/invoke', { method: 'POST',
  headers: { 'content-type': 'application/json', authorization: 'Bearer ' + a.token }, body: JSON.stringify({ definition: definition(id, name), idempotency_key: 'records-ui-' + (++keyN).toString().padStart(6, '0') }) });
  const j = await x.json(); assert(x.status === 200 && j.status === 'ok', 'propose ' + name + ': ' + JSON.stringify(j).slice(0, 300)); return j.output.request_id; };
const TITLE_A = 'Install the application Records A version 1';
const statusOf = async (page) => (await api(page, 'GET', '/api/approvals')).json.status;
const timed = async (label, cond) => { const t0 = Date.now(); const ok = await until(cond, BOUND_MS); const s = Math.round((Date.now() - t0) / 100) / 10; lags.push({ label, seconds: s, within_bound: ok }); return { ok, s }; };

let ui = { override: !!process.env.AA_UI_DIR, assets: [] };
let restore = null;
try {
  assert(url, 'the sidecar did not print its URL:\n' + log.slice(-800));
  await p.goto(url);
  assert(await until(async () => (await p.locator('nav[aria-label="Primary"] button').count()) >= 3, 30000), 'the app never drew its navigation');
  ui.assets = await p.evaluate(() => [...document.querySelectorAll('script[src],link[rel=stylesheet]')].map((e) => (e.getAttribute('src') || e.getAttribute('href') || '').split('/').pop()));
  if (process.env.AA_UI_DIR) { const index = fs.readFileSync(path.join(path.resolve(process.env.AA_UI_DIR), 'index.html'), 'utf8'); assert(ui.assets.some((a) => /^index-.*\.js$/.test(a) && index.includes(a)), 'AA_UI_DIR was not what the sidecar served: ' + ui.assets); }
  const session = await p.evaluate(() => sessionStorage.getItem('agentic_os.session'));
  assert(session, 'no session token in the page');
  agent = await connect('records agent');
  const idA = await propose(agent, 'records-a', 'Records A'); const idB = await propose(agent, 'records-b', 'Records B');
  await p.evaluate(() => { location.hash = '#/approvals'; });
  const rows = () => p.locator('section.content .row').filter({ has: p.getByRole('button', { name: /^Review/ }) });
  assert(await until(async () => (await rows().count()) === 2 && (await badge(p, 'Approvals')) === '2'), 'two waiting approvals were not listed: ' + await text(p));

  await check('R0 healthy: two waiting, the app vouches for the list, no out-of-date mark and no sentence of the app\'s about not being able to tell', async () => {
    assert((await statusOf(p)).authoritative === true, 'status not authoritative');
    assert((await p.getByTestId('pending-said').count()) === 0 && (await p.getByTestId('approvals-out-of-date').count()) === 0, 'a notice is shown on a healthy list: ' + (await text(p)).slice(0, 200));
    return 'badge 2 · 2 rows';
  });

  let said = '';
  await check('R1 the ledger is cut short while the Approvals list is open: within 10 s the list says it is out of date, shows the app\'s own sentence as written (it names the file), marks each card, offers no Approve or Reject, and the badge says "?" instead of a number or nothing', async () => {
    restore = damage.cutLedger();
    const r = await timed('R1 list follows', async () => (await p.getByTestId('approvals-out-of-date').count()) === 1);
    assert(r.ok, 'the list did not say it was out of date in time: ' + (await text(p)).slice(0, 300));
    const st = await statusOf(p); said = st.cannot_tell;
    assert(st.authoritative === false && st.state === 'stale', 'the app said ' + JSON.stringify(st));
    assert(said.includes('events.jsonl'), 'the app\'s sentence does not name the file: ' + said);
    assert((await p.getByTestId('pending-said').innerText()).trim() === said, 'the sentence on screen is not the app\'s: "' + (await p.getByTestId('pending-said').innerText()).trim() + '" vs "' + said + '"');
    assert((await content(p).getByText('Out of date', { exact: true }).count()) === 2, 'the two cards are not each marked out of date');
    assert(NO_DECISION(await buttons(p)), 'a decision is offered on an out-of-date list: ' + (await buttons(p)).join(' | '));
    assert((await badge(p, 'Approvals')) === '?', 'the Approvals badge is "' + (await badge(p, 'Approvals')) + '", expected "?"');
    await shot(p, 'r1-list-out-of-date');
    return `${r.s} s · "${said.slice(0, 120)}"`;
  });

  await check('R2 the detail of a card of that list: the app still answers it with decisions, and the screen offers none, says it cannot confirm, and does not say "you can only dismiss this"', async () => {
    const served = await api(p, 'GET', `/api/approvals/writes/${idA}`);
    assert(served.status === 200 && served.json.decisions.includes('approve'), 'the app no longer serves the card with decisions (' + served.status + '): the check below would prove nothing');
    await content(p).locator('.row').filter({ hasText: TITLE_A }).getByRole('button', { name: /^Review/ }).click({ timeout: 8000 });
    assert(await until(async () => (await p.locator('section.content h1').first().innerText()) === TITLE_A), 'the detail did not open: ' + (await text(p)).slice(0, 200));
    assert(await until(async () => (await p.getByTestId('detail-unconfirmed').count()) === 1), 'the detail does not say it cannot confirm: ' + (await text(p)).slice(0, 300));
    const b = await buttons(p), t = await text(p);
    assert(NO_DECISION(b), 'the detail offers a decision: ' + b.join(' | '));
    assert(!/only dismiss|Needs dismissal|Rejecting it dismisses/i.test(t), 'the detail talks of dismissal: ' + t.slice(0, 300));
    assert(t.includes(said), 'the app\'s sentence is not on the detail');
    await shot(p, 'r2-detail-offers-nothing');
    return 'no Approve, no Reject';
  });

  await check('R3 the ledger is put back: within 10 s the list is the app\'s answer again and the open detail offers Approve and Reject again, by itself', async () => {
    restore(); restore = null;
    const r = await timed('R3 recovers', async () => (await p.getByTestId('detail-unconfirmed').count()) === 0 && (await buttons(p)).includes('Approve'));
    assert(r.ok, 'the screen did not recover in time: ' + (await text(p)).slice(0, 300));
    assert((await statusOf(p)).authoritative === true && (await badge(p, 'Approvals')) === '2', 'badge ' + (await badge(p, 'Approvals')));
    return `${r.s} s`;
  });

  await check('R4 a byte of the ledger is flipped: the list still vouches, Approve is pressed, and the app REFUSES with a sentence (503): it is shown as written, it says nothing was done, the item stays open and listed, and the request still waits', async () => {
    restore = damage.flipLedger();
    assert((await statusOf(p)).authoritative === true, 'the damage changed the list: the check would not reach the decision');
    const answered = p.waitForResponse((r) => /\/api\/approvals\/.+\/decision$/.test(new URL(r.url()).pathname), { timeout: 15000 });
    await p.getByRole('button', { name: 'Approve', exact: true }).click({ timeout: 8000 });
    const resp = await answered; const body = await resp.json();
    assert(resp.status() === 503 && body.detail && body.detail.error === 'refused' && typeof body.detail.detail === 'string', 'the app did not refuse with a sentence: ' + resp.status() + ' ' + JSON.stringify(body).slice(0, 200));
    assert(await until(async () => (await p.getByTestId('decision-outcome').count()) === 1), 'no outcome is shown');
    const shown = (await p.getByTestId('decision-words').innerText()).trim();
    assert(shown === body.detail.detail, 'the sentence is not the app\'s as written: "' + shown + '"');
    const out = await p.getByTestId('decision-outcome').innerText();
    assert(/Not done\./.test(out) && !/Done and verified|approved/i.test(out), 'the outcome is ' + out);
    assert((await p.locator('section.content h1').first().innerText()) === TITLE_A, 'the item is gone from the screen');
    restore(); restore = null;
    const pending = (await api(p, 'GET', '/api/approvals')).json.waiting.map((c) => c.ref);
    assert(pending.includes('writes/' + idA), 'the request does not wait any more: ' + pending);
    await p.getByRole('button', { name: 'All approvals' }).click();
    assert(await until(async () => (await rows().count()) === 2), 'the list does not show both waiting: ' + (await text(p)).slice(0, 300));
    await shot(p, 'r4-refusal-shown-as-written');
    return `"${shown.slice(0, 140)}"`;
  });

  await check('R5 the request record is damaged just as Approve is pressed: the app answers a bare 500; the screen says the decision was NOT CONFIRMED, never that it was done or not done, offers nothing more, and the request still waits afterwards', async () => {
    await content(p).locator('.row').filter({ hasText: TITLE_A }).getByRole('button', { name: /^Review/ }).click({ timeout: 8000 });
    assert(await until(async () => (await buttons(p)).includes('Approve')), 'the detail does not offer Approve before the damage: ' + (await text(p)).slice(0, 200));
    await p.route('**/api/approvals/**/decision', async (route) => { restore = damage.breakRequests(); await route.continue(); });
    const answered = p.waitForResponse((r) => /\/api\/approvals\/.+\/decision$/.test(new URL(r.url()).pathname), { timeout: 15000 });
    await p.getByRole('button', { name: 'Approve', exact: true }).click({ timeout: 8000 });
    const resp = await answered; await p.unroute('**/api/approvals/**/decision');
    assert(resp.status() === 500, 'the app answered ' + resp.status() + ', expected a bare 500');
    assert(await until(async () => (await p.getByTestId('decision-outcome').count()) === 1), 'no outcome is shown');
    const out = await p.getByTestId('decision-outcome').innerText();
    assert((await p.getByTestId('decision-outcome').getAttribute('data-outcome')) === 'unconfirmed', 'the outcome is not "unconfirmed": ' + out);
    assert(/The decision was not confirmed/.test(out) && !/Not done\.|Done and verified|was approved/i.test(out), 'the outcome says: ' + out);
    assert(await until(async () => (await p.getByTestId('detail-unconfirmed').count()) === 1 && NO_DECISION(await buttons(p))), 'the screen still offers a decision after an unconfirmed one: ' + (await buttons(p)).join(' | '));
    await shot(p, 'r5-not-confirmed');
    restore(); restore = null;
    assert(await until(async () => (await buttons(p)).includes('Approve')), 'the screen did not come back after the record was put back: ' + (await text(p)).slice(0, 300));
    const pending = (await api(p, 'GET', '/api/approvals')).json.waiting.map((c) => c.ref);
    assert(pending.includes('writes/' + idA), 'the request does not wait any more: ' + pending);
    return 'not confirmed · the request waits';
  });

  await check('R6 a second window of the same person, opened while the ledger is cut short: it says the app cannot confirm (the app\'s sentence, naming the file), never says "Nothing is waiting", shows "?" on the badge, and a direct link to a card offers no decision', async () => {
    restore = damage.cutLedger();
    const q = await open();
    await q.addInitScript((t) => { try { sessionStorage.setItem('agentic_os.session', t); } catch { } }, session);
    await q.goto(origin + '/#/approvals');
    assert(await until(async () => (await q.getByTestId('pending-said').count()) === 1, 30000), 'the new window does not say it cannot confirm: ' + (await text(q)).slice(0, 300));
    const st = (await api(q, 'GET', '/api/approvals')).json.status;
    assert(st.authoritative === false, 'the app vouches: ' + JSON.stringify(st));
    assert((await q.getByTestId('pending-said').innerText()).trim() === st.cannot_tell && st.cannot_tell.includes('events.jsonl'), 'the sentence is not the app\'s: ' + st.cannot_tell);
    const t = await text(q);
    assert(!/Nothing is waiting\.|Nothing needs you/.test(t) && (await badge(q, 'Approvals')) === '?', 'the screen says nothing waits or has no "?": ' + t.slice(0, 300) + ' badge=' + (await badge(q, 'Approvals')));
    await q.evaluate((id) => { location.hash = '#/approvals/writes:' + id; }, idA);
    assert(await until(async () => (await q.locator('section.content h1').first().innerText()) === TITLE_A && (await q.getByTestId('pending-said').count()) === 1), 'the direct link did not open the card with the notice: ' + (await text(q)).slice(0, 300));
    assert(NO_DECISION(await buttons(q)), 'a direct link offers a decision: ' + (await buttons(q)).join(' | '));
    await shot(q, 'r6-fresh-window-cannot-tell');
    await q.close(); restore(); restore = null;
    return st.cannot_tell.slice(0, 140);
  });

  // R8 and R9: the ledger is DELETED while the list is open (a cut ledger is R1). With its checkpoint kept, and with its checkpoint deleted too.
  const ledgerFiles = () => { const f = find('events.jsonl'); return [f, f + '.anchor']; };
  const missingLedger = async (tag, alsoCheckpoint) => {
    await p.evaluate(() => { location.hash = '#/approvals'; });
    assert(await until(async () => (await rows().count()) === 2 && (await statusOf(p)).authoritative === true && (await badge(p, 'Approvals')) === '2'),
      'the list is not healthy before the damage: ' + (await text(p)).slice(0, 300));
    const cardB = (await api(p, 'GET', '/api/approvals')).json.waiting.find((c) => c.ref === 'writes/' + idB);
    assert(cardB && cardB.digest, 'the second request is not listed with its digest before the damage');
    const files = ledgerFiles(); const deleted = alsoCheckpoint ? files : files.slice(0, 1);
    restore = await damage.deleteLedger(alsoCheckpoint);
    const r = await timed(tag + ' list follows', async () => (await p.getByTestId('approvals-out-of-date').count()) === 1);
    assert(r.ok, 'the list did not say it was out of date in time: ' + (await text(p)).slice(0, 300));
    const st = await statusOf(p);
    assert(st.authoritative === false && st.state === 'stale', 'the app said ' + JSON.stringify(st));
    assert(st.cannot_tell.includes('events.jsonl'), 'the app\'s sentence does not name the file: ' + st.cannot_tell);
    assert((await p.getByTestId('pending-said').innerText()).trim() === st.cannot_tell, 'the sentence on screen is not the app\'s: "' + (await p.getByTestId('pending-said').innerText()).trim() + '"');
    const t = await text(p);
    assert(!/Nothing is waiting|Nothing needs you/i.test(t), 'the screen says nothing waits: ' + t.slice(0, 300));
    assert(NO_DECISION(await buttons(p)), 'a decision is offered while the ledger is gone: ' + (await buttons(p)).join(' | '));
    assert((await badge(p, 'Approvals')) === '?', 'the Approvals badge is "' + (await badge(p, 'Approvals')) + '", expected "?"');
    await shot(p, tag + '-ledger-deleted');
    // what the screen does not offer is asked of the app directly: a rejection, and a new proposal of the agent. Each is refused and makes no ledger.
    const decided = await api(p, 'POST', `/api/approvals/${cardB.source}/${cardB.id}/decision`, { decision: 'reject', digest: cardB.digest });
    assert(decided.status !== 200, 'the app took a rejection while the ledger is gone: ' + JSON.stringify(decided.json).slice(0, 300));
    const proposed = await fetch(origin + '/api/agent-gateway/capabilities/apps.request_install/invoke', { method: 'POST', headers: { 'content-type': 'application/json', authorization: 'Bearer ' + agent.token },
      body: JSON.stringify({ definition: definition('records-' + tag.toLowerCase(), 'Records ' + tag), idempotency_key: 'records-ui-' + (++keyN).toString().padStart(6, '0') }) });
    const pj = await proposed.json().catch(() => ({}));
    assert(!(proposed.status === 200 && pj.status === 'ok'), 'the app took a new proposal while the ledger is gone: ' + JSON.stringify(pj).slice(0, 300));
    const again = madeAgain(deleted);
    assert(again.length === 0, 'made again while the ledger is gone: ' + again.join(', '));
    restore(); restore = null;
    const back = await timed(tag + ' recovers', async () => (await statusOf(p)).authoritative === true && (await badge(p, 'Approvals')) === '2' && (await p.getByTestId('approvals-out-of-date').count()) === 0);
    assert(back.ok, 'the list did not come back in time once the files were put back: ' + (await text(p)).slice(0, 300));
    const pending = (await api(p, 'GET', '/api/approvals')).json.waiting.map((c) => c.ref).sort();
    assert(JSON.stringify(pending) === JSON.stringify(['writes/' + idA, 'writes/' + idB].sort()), 'the same two requests do not wait after the files were put back: ' + pending);
    return `${r.s} s · "${st.cannot_tell.slice(0, 120)}" · decision ${decided.status} · proposal ${proposed.status} ${pj.status || ''}`;
  };

  await check('R8 the ledger is deleted while the Approvals list is open, its checkpoint kept: within 10 s the list says it is out of date with the app\'s own sentence (it names the file), never says "Nothing is waiting", offers no Approve or Reject, the badge says "?"; a rejection and a new proposal sent to the app are refused, no ledger is made again, and once the file is put back the same two requests wait', async () => missingLedger('R8', false));

  await check('R9 the ledger and its checkpoint are both deleted while the Approvals list is open: the same, and neither file is made again', async () => missingLedger('R9', true));

  await check('R7 the agent is disconnected while its approval is open: within 10 s Approve is gone, only Reject is offered, and the screen says it can only be dismissed', async () => {
    await p.evaluate(() => { location.hash = '#/approvals'; });
    assert(await until(async () => (await rows().count()) === 2), 'the list did not come back: ' + (await text(p)).slice(0, 300));
    await content(p).locator('.row').filter({ hasText: TITLE_A }).getByRole('button', { name: /^Review/ }).click({ timeout: 8000 });
    assert(await until(async () => (await buttons(p)).includes('Approve')), 'the detail does not offer Approve before: ' + (await text(p)).slice(0, 200));
    const rv = await api(p, 'POST', `/api/local-agents/${agent.id}/revoke`, {}); assert(rv.status === 200, 'revoke ' + rv.status);
    const r = await timed('R7 detail follows', async () => !(await buttons(p)).includes('Approve'));
    assert(r.ok, 'Approve is still offered after the agent was disconnected: ' + (await buttons(p)).join(' | '));
    assert((await buttons(p)).includes('Reject') && /dismiss/i.test(await text(p)), 'Reject / dismissal wording missing: ' + (await text(p)).slice(0, 300));
    await shot(p, 'r7-agent-disconnected');
    return `${r.s} s`;
  });

  await check('no uncaught page error in any window', async () => { assert(pageErrors.length === 0, pageErrors.join('; ')); return 'none'; });
} catch (e) { results.push({ name: 'the run stopped', status: 'FAIL', detail: (String(e && e.stack || e).slice(0, 500) + await whereWeWere(ctx, log).catch(() => '')).slice(0, 1800) }); await shot(p, 'stopped'); }
try { if (restore) restore(); } catch { }
await browser.close().catch(() => { });
try { proc.stdin.end(); } catch { }
await Promise.race([new Promise((r) => proc.once('exit', r)), nap(5000)]); try { proc.kill(); } catch { }
const failed = results.filter((r) => r.status !== 'PASS');
const out = { passed: results.length - failed.length, failed: failed.length, browser: BROWSER, ui, results, lags };
if (outFile) fs.writeFileSync(outFile, JSON.stringify(out, null, 1));
if (evDir) fs.writeFileSync(path.join(evDir, 'approval_records_evidence.json'), JSON.stringify(out, null, 1));
console.log(`${out.passed} passed, ${out.failed} failed (${BROWSER}${ui.override ? ', UI OVERRIDE: not the pinned bundle' : ''})`);
process.exit(failed.length ? 1 : 0);
