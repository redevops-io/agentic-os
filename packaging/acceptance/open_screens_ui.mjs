// Screens that stay OPEN, in a real browser against a real sidecar. pending_ui.mjs navigates into a screen before it reads it, so it
// only ever tests a freshly mounted screen. A person leaves a screen open: this run opens each screen ONCE, before anything waits, and
// never navigates, clicks, focuses away or reloads it again. It only reads what the open screen shows while another tab and a connected
// agent change what waits:
//
//   nothing -> one -> two -> reject -> approve -> agent disconnected -> pending source unreadable -> recovered -> dismissed
//   -> unreadable with nothing waiting -> recovered -> forbidden / unsupported / failing / unreachable -> recovered
//
// Screens held open: Today, Attention, Summary, Approvals, the Portfolio health dashboard, the Sidekick panel (over Activity; asking
// again is the only action it gets), an approval's detail, and the menu badges on every one of them. A page marker set at the first load
// proves at the end that none of them was reloaded or moved. While what waits is not known, no open screen may say that nothing needs
// the person, and no badge may disappear or keep showing a number.
//
// One more tab is the person who goes elsewhere before something changes and comes back afterwards, with the app's own menu and tabs and no
// reload: Summary (and Today and Attention) must show the change on return.
//
// A second tab, which navigates freely, then checks that every link to an approval lands on that approval.
//
// HOW SOON. The promise is: while the window is visible, every surface shows a change in what waits within 10 seconds, measured from the
// moment the app has done it (docs/PENDING_DECISIONS.md in redevops-projects). Every surface and transition is timed (polled every 250 ms,
// all surfaces at once, so a figure is over by at most about half a second) and listed in the result under "latency". Also checked: a window
// that was hidden shows what happened within the same bound of returning (visibility is EMULATED: a headless browser cannot really hide a
// window, so this says nothing about a browser's own timer throttling).
//
// Transitions: proposed, a second proposed, rejected, approved, agent disconnected, agent authority expired, proposal expired, approvals
// unreadable and readable again, dismissed. WITHDRAWING a proposal is reported UNSUPPORTED: the product offers an agent no way to do it.
// Identity: two agents propose applications with the SAME title; each is opened from Today, Attention, Summary and a drill-down, and the
// opened detail is checked by id, by who asked and by the proposed definition.
//
// Nothing here waits a fixed time and then judges: every read waits on a condition until a stated limit, because a slow machine may show a
// loading line for many seconds before the answer.
//
// Finally, screens are opened WHILE requests fail (403, 404, 500, 503, a body that is not JSON, no connection; and the app's answer to
// "what do you offer?" failing). Each must say plainly that it could not be loaded, never "Loading…" for ever, never "nothing", never the
// transport's own words, never "part of the installed app", offer a retry, and recover by itself, without a reload, when the source returns.
// A 401 is different in the installed app: the local gate's script (not the UI bundle) takes it as a lost session, hides the app and shows
// its sign-in panel, whose retry is a fresh link from the app's window. For 401 the check is that panel.
//
//   node open_screens_ui.mjs <path to redevops-sidecar> <result.json> [<directory for screenshots and the JSON evidence>]
//   needs: playwright (or @playwright/test) resolvable from $PW_ROOT (a directory with node_modules) and its browser installed.
//   AA_BROWSER=chromium (default) | webkit.  AA_STAGE_DEADLINE_S (default 40): how long an open screen may take to follow a change.
//   AA_FIRSTLOAD_DEADLINE_S (default 25): how long a screen opened while requests fail may take to say so.
//   AA_UI_DIR=<a built UI directory>: serve that UI instead of the one inside the sidecar (to qualify a UI change before it is pinned).
//     The result says so (ui.override = true): such a run is NOT evidence about the pinned bundle.
//
// The sidecar runs in a throwaway profile. "The pending source cannot be read" is real: the first bytes of the throwaway profile's
// approval store are overwritten, then restored. Forbidden, unsupported, a failing route and an unreachable app cannot be produced by
// the desktop app for its own person, so for those the browser answers in the app's place; those checks are marked "(simulated)".
import { createRequire } from 'node:module';
import { spawn } from 'node:child_process';
import os from 'node:os'; import fs from 'node:fs'; import path from 'node:path';
const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
let pw; try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
const [side, outFile, evDir] = process.argv.slice(2);
const BROWSER = process.env.AA_BROWSER || 'chromium';
const DEADLINE_MS = Number(process.env.AA_STAGE_DEADLINE_S || 40) * 1000;
const BOUND_S = 10;                                   // the promise; not configurable: a run with another number would not be a test of it
const FIRSTLOAD_MS = Number(process.env.AA_FIRSTLOAD_DEADLINE_S || 25) * 1000;
const results = []; const lags = [];
if (evDir) fs.mkdirSync(evDir, { recursive: true });
const record = (name, ok, detail) => { results.push({ name, status: ok ? 'PASS' : 'FAIL', detail: String(detail ?? '').slice(0, 700) }); console.log((ok ? 'PASS  ' : 'FAIL  ') + name + (ok ? '' : '  | ' + String(detail).slice(0, 400))); };
const unsupported = (name, why) => { results.push({ name, status: 'UNSUPPORTED', detail: why }); console.log('UNSUPPORTED  ' + name + '  | ' + why); };
const check = async (name, fn) => { try { record(name, true, await fn()); } catch (e) { record(name, false, e && e.message || e); } };
const assert = (c, m) => { if (!c) throw new Error(m); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'aa-openui-'));
const port = 29500 + Math.floor(Math.random() * 190);
const env = { PATH: process.env.PATH, HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'Local'), APPDATA: path.join(home, 'AppData'), XDG_STATE_HOME: path.join(home, 'state'),
  XDG_DATA_HOME: path.join(home, 'share'), TMPDIR: process.env.TMPDIR || os.tmpdir(), TEMP: process.env.TEMP || os.tmpdir(), TMP: process.env.TMP || os.tmpdir(),
  SYSTEMROOT: process.env.SYSTEMROOT || '', LANG: 'C.UTF-8', PROJECTS_PORT: String(port) };
if (process.env.PYTHONPATH) env.PYTHONPATH = process.env.PYTHONPATH;
if (process.env.AA_UI_DIR) env.PROJECTS_UI_DIR = path.resolve(process.env.AA_UI_DIR);
// an installed sidecar is one file; a source checkout is a command ("python path/sidecar_main.py"), which needs no wrapper script on any system
const launchOf = (side, args) => { const words = fs.existsSync(side) ? [side] : side.split(' '); return [words[0], [...words.slice(1), ...args]]; };
const proc = spawn(...launchOf(side, ['serve', '--exit-on-stdin-eof']), { env, stdio: ['pipe', 'pipe', 'pipe'] });
let log = ''; proc.stdout.on('data', (d) => log += d); proc.stderr.on('data', (d) => log += d);
let url; for (let i = 0; i < 240 && !url && proc.exitCode === null; i++) { await sleep(500); url = (log.match(/https?:\/\/127\.0\.0\.1:\d+\/#lc=[A-Za-z0-9_-]+/) || [])[0]; }
const origin = url ? new URL(url).origin : '';
const browser = await pw[BROWSER].launch();
const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
const pageErrors = []; let consoleErrors = []; let faulted = false;
const watch = (p, who) => {
  p.on('console', (m) => { if (m.type() === 'error' && !faulted) consoleErrors.push(who + ': ' + m.text().slice(0, 200)); });
  p.on('pageerror', (e) => pageErrors.push(who + ': ' + String(e).slice(0, 200)));
};

// ── the person's other tab: it makes the changes, with the app's own buttons for every decision ──────────────────
const actor = await ctx.newPage(); watch(actor, 'actor');
const api = (method, route, body) => actor.evaluate(async ([m, r, b]) => { const x = await fetch(r, { method: m, headers: { 'content-type': 'application/json' }, body: b === undefined ? undefined : JSON.stringify(b) });
  const raw = await x.text(); let j = null; try { j = JSON.parse(raw); } catch { } return { status: x.status, json: j, text: j === null ? raw.slice(0, 600) : '' }; }, [method, route, body]);
let sessionItems = [];
// the screen has drawn something that is not its loading line (a condition with a limit, never a fixed pause)
const drawn = (p, ms = 20000) => p.waitForFunction(() => { const c = document.querySelector('section.content'); const t = (c?.innerText || '').trim(); return !!t && !/^(today\s*)?(loading|checking the deployment)/i.test(t); }, null, { timeout: ms }).catch(() => { });
// visibility is emulated: a headless browser cannot hide a window. The app sees what a hidden page would report, and the event.
const VISIBILITY = () => { Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => (window.__aaHidden ? 'hidden' : 'visible') }); Object.defineProperty(document, 'hidden', { configurable: true, get: () => !!window.__aaHidden }); };
const setHidden = (p, hidden) => p.evaluate((h) => { window.__aaHidden = h; document.dispatchEvent(new Event('visibilitychange')); if (!h) window.dispatchEvent(new Event('focus')); else window.dispatchEvent(new Event('blur')); }, hidden);
// A new tab with the same session (what "duplicate tab" does): the app keeps its session per tab.
const tab = async (who, hash) => {
  const p = await ctx.newPage(); watch(p, who);
  await p.addInitScript((items) => { for (const [k, v] of items) if (window.sessionStorage.getItem(k) === null) window.sessionStorage.setItem(k, v); }, sessionItems);
  await p.addInitScript(VISIBILITY);
  await p.goto(origin + '/' + hash); await drawn(p);
  return p;
};
const nav = (p, name) => p.locator('nav[aria-label="Primary"] button, nav[aria-label="Settings"] button').filter({ hasText: new RegExp('^\\s*[^A-Za-z]*' + name + '(?![A-Za-z])') }).first();
const flat = (t) => String(t || '').replace(/\s+/g, ' ').trim();
// one atomic read: counting and then reading would wait (30 s) for an element that left in between, such as a badge that just cleared
const text = async (loc) => flat(await loc.evaluateAll((els) => (els.length ? els[0].innerText : '')));
const heading = (p) => text(p.locator('section.content h1'));

const definition = (id, name) => ({ schema: 'aos.app-definition/v1', id, name, version: 1, summary: name + ' for the acceptance run.', capabilities: [],
  state: { collections: [{ name: 'notes', max_records: 50, fields: [{ name: 'text', type: 'text', required: true }] }] },
  views: [{ id: 'main', title: name, blocks: [{ type: 'records', collection: 'notes', columns: ['text'] }, { type: 'approvals' }] }] });
let keyN = 0;
// After every connect and revoke, the agent's state in all three places it lives: the app's list (GET /api/local-agents), its token file and its
// authority envelope (the throwaway profile's authority.db, read-only). What the call answered must match all three: a connect that failed
// leaves no agent anywhere, a connect that succeeded leaves all three, a revoke leaves none active. Each check is kept as evidence.
const agentStates = [];
const findUnder = (dir, test, depth = 8) => { if (depth < 0) return null; let es; try { es = fs.readdirSync(dir, { withFileTypes: true }); } catch { return null; }
  for (const e of es) { const f = path.join(dir, e.name); if (test(e, f)) return f; if (e.isDirectory()) { const x = findUnder(f, test, depth - 1); if (x) return x; } } return null; };
const authorityOf = async (agentId) => {
  const db = findUnder(home, (e) => e.isFile() && e.name === 'authority.db'); if (!db) return { store: 'no authority.db in the profile' };
  let sqlite; try { sqlite = await import('node:sqlite'); } catch { return { store: 'node:sqlite is not available to read it' }; }
  const d = new sqlite.DatabaseSync(db, { readOnly: true });
  try { const key = 'local:' + agentId;
    return { envelopes: d.prepare('SELECT COUNT(*) AS n FROM envelopes WHERE mission_id = ?').get(key).n, revoked: d.prepare('SELECT COUNT(*) AS n FROM revoked WHERE mission_id = ?').get(key).n };
  } catch (e) { return { store: 'unreadable: ' + String(e && e.message || e).slice(0, 160) }; } finally { d.close(); } };
const agentState = async (call, status, { id = '', name = '' } = {}) => {
  const ls = await api('GET', '/api/local-agents'); const rows = ((ls.json || {}).agents || []).filter((a) => (id && a.id === id) || (!id && name && a.name === name));
  const ids = id ? [id] : rows.map((a) => a.id); const tokDir = findUnder(home, (e) => e.isDirectory() && e.name === 'tokens');
  const leftovers = tokDir ? fs.readdirSync(tokDir).filter((f) => ids.some((x) => f.startsWith(x))) : [];
  const st = { call, status, id: id || null, name: name || null, list_status: ls.status, listed: rows.map((a) => ({ id: a.id, active: a.active === true })),
    token_files: leftovers, authority: {} };
  for (const x of ids) st.authority[x] = await authorityOf(x);
  agentStates.push(st); return st; };
const consistent = (st, connected) => { const errs = []; const active = st.listed.filter((a) => a.active);
  if (connected) { if (active.length !== 1) errs.push(`listed active ${active.length} times`); if (!st.token_files.some((f) => f.endsWith('.token'))) errs.push('no token file');
    for (const [x, a] of Object.entries(st.authority)) if (a.envelopes === 0 || a.revoked) errs.push(`${x}: no live authority ${JSON.stringify(a)}`); }
  else { if (active.length) errs.push(`still listed as connected: ${active.map((a) => a.id).join(', ')}`); if (st.token_files.length) errs.push(`token material left: ${st.token_files.join(', ')}`);
    for (const [x, a] of Object.entries(st.authority)) if (a.envelopes > 0 && !a.revoked) errs.push(`${x}: authority still live`); }
  return errs; };
const connectFor = async (label, days) => { const r = await api('POST', '/api/local-agents', { name: label, grants: ['apps.use', 'apps.install'], days });
  if (r.status !== 200) { const st = await agentState('connect', r.status, { name: label }); const errs = consistent(st, false);
    if (errs.length) record(`agent state :: a connect that failed (${r.status}) left the agent "${label}" connected`, false, errs.join('; ') + ' | ' + JSON.stringify(st));
    assert(false, 'connect: ' + r.status + ' ' + (JSON.stringify(r.json) || r.text) + ' | state after it: ' + JSON.stringify(st)); }
  const st = await agentState('connect', 200, { id: r.json.agent.id }); const errs = consistent(st, true); if (errs.length) record(`agent state :: connected "${label}"`, false, errs.join('; '));
  return { id: r.json.agent.id, token: fs.readFileSync(r.json.token_file, 'utf8').trim() }; };
const connect = (label) => connectFor(label, 30);
const revokeAgent = async (id) => { const r = await api('POST', `/api/local-agents/${id}/revoke`, {});
  const st = await agentState('revoke', r.status, { id }); const errs = consistent(st, r.status !== 200);
  if (errs.length) record(`agent state :: revoke answered ${r.status} for ${id}`, false, errs.join('; ') + ' | ' + JSON.stringify(st));
  return r; };
const propose = async (a, id, name) => { const x = await fetch(origin + '/api/agent-gateway/capabilities/apps.request_install/invoke', { method: 'POST',
  headers: { 'content-type': 'application/json', authorization: 'Bearer ' + a.token }, body: JSON.stringify({ definition: definition(id, name), idempotency_key: 'open-ui-' + (++keyN).toString().padStart(6, '0') }) });
  const j = await x.json(); assert(x.status === 200 && j.status === 'ok', 'propose ' + name + ': ' + JSON.stringify(j).slice(0, 300)); return Date.now(); };    // when the app had done it
const title = (name) => `Install the application ${name} version 1`;
const waitingNow = async () => (await api('GET', '/api/approvals')).json.waiting;
const cardOf = async (t) => { const c = (await waitingNow()).find((x) => x.title === t); assert(c, 'not waiting in the app: ' + t); return c; };
// the person decides with the app's own button in the other tab; the time returned is when the app answered that it had done it
const decideWithButton = async (t, button, by = null) => {
  await nav(actor, 'Today').click(); await nav(actor, 'Approvals').click();
  if (by) { const c = (await waitingNow()).find((x) => x.title === t && x.requested_by === by); await actor.evaluate((h) => { window.location.hash = h; }, `#/approvals/${c.source}:${c.id}`); }
  else await actor.getByRole('button', { name: `Review: ${t}`, exact: true }).click({ timeout: 30000 });
  const names = [].concat(button); await actor.locator('section.content .actions button').filter({ hasText: new RegExp('^(' + names.join('|') + ')$') }).first().waitFor({ timeout: 30000 });
  for (const n of names) {
    const b = actor.getByRole('button', { name: n, exact: true });
    if (!(await b.count())) continue;
    const answered = actor.waitForResponse((r) => /\/api\/approvals\/.+\/decision$/.test(new URL(r.url()).pathname), { timeout: 30000 });
    await b.click(); const r = await answered; const at = Date.now();
    assert(r.ok(), `${n} was refused: ${r.status()}`);
    await b.waitFor({ state: 'detached', timeout: 30000 }).catch(() => { });
    return at;
  }
  throw new Error('no button ' + names.join(' / ') + ' for ' + t);
};

// ── the real fault: the approval store of the THROWAWAY profile becomes unreadable, then is put back ─────────────
const findStore = (dir) => { for (const e of fs.readdirSync(dir, { withFileTypes: true })) { const f = path.join(dir, e.name);
  if (e.isDirectory()) { const g = findStore(f); if (g) return g; } else if (e.name === 'requests.sqlite' && path.basename(dir) === 'writes') return f; } return null; };
let header = null, store = null;
const writeHeader = (bytes) => { const fd = fs.openSync(store, 'r+'); try { fs.writeSync(fd, bytes, 0, bytes.length, 0); } finally { fs.closeSync(fd); } };
const breakStore = () => { store = findStore(home); assert(store && fs.realpathSync(store).startsWith(fs.realpathSync(home)), 'no approval store in the throwaway profile'); header = fs.readFileSync(store).subarray(0, 100); header = Buffer.from(header); faulted = true; writeHeader(Buffer.alloc(100, 0x5a)); };
const mendStore = () => { if (header) writeHeader(header); header = null; };

// ── what an open screen shows ───────────────────────────────────────────────────────────────────────────────────
const badge = async (p, name) => text(nav(p, name).locator('.badge'));
const NOTHING = /nothing needs (you|a person)|no items need you|nothing is waiting\.|nothing is waiting for a decision|(?<!\d)0 item\(s\) waiting|nothing is waiting for a person|waiting for a person\s+0(?!\d)|nothing needs a person/i;
const CANNOT = /cannot (tell|confirm|show|be read)|can't tell|can’t tell|out of date/i;
// only what is on the screen: innerText also returns the text of a hidden element, and the gate's sign-in panel hides the whole app
const content = async (p) => (await p.evaluate(() => !!document.querySelector('#root[hidden]'))) ? '[the app is hidden: ' + flat(await p.locator('body').innerText()).slice(0, 200) + ']' : text(p.locator('section.content'));
const needsCard = (p) => p.locator('section.content .card').filter({ has: p.locator('.hd', { hasText: 'Needs you' }) }).first();
const rowTexts = async (loc) => (await loc.allInnerTexts()).map(flat);

// each reader returns a list of problems; empty = the open screen shows what the stage expects
const screens = {
  async today(p, x) {
    const bad = [], all = await content(p), h = await heading(p), rows = await rowTexts(p.locator('section.queue .trow')), aside = await text(p.locator('aside[aria-label="Item details"]'));
    if (x.answered) {
      const n = x.waiting.length, want = n ? `${n} thing${n === 1 ? '' : 's'} ${n === 1 ? 'needs' : 'need'} your decision.` : 'Nothing needs you right now.';
      if (h !== want) bad.push(`headline '${h}', expected '${want}'`);
      if (rows.length !== n) bad.push(`${rows.length} queue rows, expected ${n}: ${JSON.stringify(rows).slice(0, 200)}`);
      for (const t of x.waiting) if (!rows.some((r) => r.includes(t.title))) bad.push('queue does not list ' + t.title);
      for (const t of x.decided) if ((rows.join(' ') + ' ' + aside).includes(t)) bad.push('still shows the decided ' + t);
      if (!n && !/nothing needs you right now/i.test(all)) bad.push('does not say that nothing needs the person');
      if (n && /nothing needs you/i.test(all)) bad.push('says nothing needs you while ' + n + ' wait');
    } else {
      if (NOTHING.test(all)) bad.push('says "nothing" while what waits is not known: ' + all.match(NOTHING)[0]);
      if (!CANNOT.test(all)) bad.push('does not say it cannot tell: ' + all.slice(0, 200));
    }
    return bad;
  },
  async attention(p, x) {
    const bad = [], all = await content(p);
    const rows = await rowTexts(p.locator('section.content .card:not([data-testid="attention-cannot-tell"]) .row'));
    const approvals = rows.filter((r) => !/I cannot (tell|confirm)/i.test(r));
    if (x.answered) {
      const n = x.waiting.length;
      if (approvals.length !== n) bad.push(`${approvals.length} rows, expected ${n}: ${JSON.stringify(approvals).slice(0, 200)}`);
      for (const t of x.waiting) if (!approvals.some((r) => r.includes(t.title))) bad.push('does not list ' + t.title);
      for (const t of x.decided) if (all.includes(t)) bad.push('still shows the decided ' + t);
      if (!n && !/no items need you|nothing needs you/i.test(all)) bad.push('does not say that nothing needs the person: ' + all.slice(0, 200));
      if (n && NOTHING.test(all)) bad.push('says "nothing" while ' + n + ' wait');
    } else {
      if (NOTHING.test(all)) bad.push('says "nothing" while what waits is not known: ' + all.match(NOTHING)[0]);
      if (!CANNOT.test(all)) bad.push('does not say it cannot tell: ' + all.slice(0, 200));
    }
    return bad;
  },
  async summary(p, x) {
    const bad = [], card = needsCard(p);
    if (!(await card.count())) return ['no "Needs you" card: ' + (await content(p)).slice(0, 200)];
    const count = await text(card.locator('.hd .eyebrow')), body = await text(card), rows = await rowTexts(card.locator('.bd .row'));
    if (x.answered) {
      const n = x.waiting.length;
      if (count !== String(n)) bad.push(`"Needs you ${count}", expected ${n}`);
      for (const t of x.waiting) if (!rows.some((r) => r.includes(t.title))) bad.push('does not list ' + t.title);
      for (const t of x.decided) if (body.includes(t)) bad.push('still lists the decided ' + t);
      if (n && NOTHING.test(body)) bad.push('says "nothing" while ' + n + ' wait');
    } else {
      if (/^\d+$/.test(count)) bad.push(`"Needs you ${count}" is a number while what waits is not known`);
      if (NOTHING.test(body)) bad.push('says "nothing" while what waits is not known');
      if (!CANNOT.test(body)) bad.push('does not say it cannot tell: ' + body.slice(0, 200));
    }
    return bad;
  },
  async approvals(p, x) {
    const bad = [], all = await content(p), rows = p.locator('section.content .row');
    const review = await p.locator('section.content .row button[aria-label^="Review:"]').count(), texts = await rowTexts(rows);
    if (x.answered) {
      const n = x.waiting.length;
      if (review !== n) bad.push(`${review} waiting rows, expected ${n}: ${JSON.stringify(texts).slice(0, 200)}`);
      for (const t of x.waiting) if (!(await p.getByRole('button', { name: `Review: ${t.title}`, exact: true }).count())) bad.push('does not list as waiting: ' + t.title);
      for (const t of x.decided) if (await p.getByRole('button', { name: `Review: ${t}`, exact: true }).count()) bad.push('still offers to review the decided ' + t);
      if (!n && !/nothing is waiting/i.test(all)) bad.push('does not say that nothing is waiting: ' + all.slice(0, 200));
      if (CANNOT.test(all)) bad.push('says it cannot tell while the app answers');
    } else {
      if (NOTHING.test(all)) bad.push('says "nothing" while what waits is not known: ' + all.match(NOTHING)[0]);
      if (!CANNOT.test(all) && !/could not be read|did not answer/i.test(all)) bad.push('does not say it cannot tell: ' + all.slice(0, 200));
      if (x.state === 'forbidden') for (const t of x.known) if (all.includes(t)) bad.push('lists an approval to a caller who may not see it: ' + t);
    }
    return bad;
  },
  async dashboards(p, x) {
    const bad = [], all = await content(p);
    if (x.answered) {
      // the summary's own words (#1163): "nothing is waiting for a person", "1 item waiting…", "2 items waiting…" ("N item(s)" before it)
      const n = x.waiting.length, s = all.match(/(\d+) items?(?:\(s\))? waiting for a person/) || (/\bnothing is waiting for a person\b/.test(all) ? [null, '0'] : null), tile = all.match(/Waiting for a person\s*(\d+)/);
      if (!s || Number(s[1]) !== n) bad.push(`summary says ${s ? s[1] : 'nothing about waiting'}, expected ${n}`);
      if (!tile || Number(tile[1]) !== n) bad.push(`tile says ${tile ? tile[1] : '?'}, expected ${n}`);
      for (const t of x.decided) if (all.includes(t)) bad.push('still shows the decided ' + t);
    } else {
      // (simulated) states leave the dashboard's own numbers as the healthy server computed them; the screen must still say it cannot tell
      if (!x.simulated && NOTHING.test(all)) bad.push('says "nothing" while what waits is not known: ' + all.match(NOTHING)[0]);
      if (!CANNOT.test(all)) bad.push('does not say it cannot tell: ' + all.slice(0, 200));
    }
    return bad;
  },
  async drill(p, x) {
    const d = await text(p.locator('aside.drill')); if (!d) return ['the drill-down is no longer open'];
    const bad = [];
    if (x.answered) {
      const n = x.waiting.length, opens = await p.locator('aside.drill button[aria-label^="Open in Approvals:"]').count();
      if (opens !== n) bad.push(`${opens} records that open in Approvals, expected ${n}: ${d.slice(0, 200)}`);
      for (const t of x.waiting) if (!d.includes(t.title)) bad.push('does not list ' + t.title);
      for (const t of x.decided) if (d.includes(t)) bad.push('still lists the decided ' + t);
    } else {
      if (!x.simulated && /no record is behind this number|(?<!\d)0 records?\b/i.test(d)) bad.push('says "no record" while what waits is not known');
      if (!CANNOT.test(d)) bad.push('does not say it cannot tell: ' + d.slice(0, 200));
    }
    return bad;
  },
  async pill(p, x) {
    const said = await text(p.locator('.toasts'));
    if (!x.answered) return /last known|can't tell|can’t tell/i.test(said) ? [] : [`the "needs you" pill says '${said || '(it is gone)'}' while what waits is not known`];
    const folded = said.match(/^(\d+) needs? you/); let n;
    if (folded) n = Number(folded[1]);
    else { const items = await p.locator('.toasts .toast:not(.more):not(.chip)').count(); const more = said.match(/and (\d+) more/); n = items + (more ? Number(more[1]) : 0); }
    return n === x.waiting.length && !/last known|can't tell/i.test(said) ? [] : [`the "needs you" pill counts ${n} ('${said.slice(0, 120)}'), expected ${x.waiting.length}`];
  },
  async title(p, x) {
    const t = await p.title(), n = x.waiting.length;
    const ok = !x.answered ? /^\(\?\) /.test(t) : n ? t.startsWith(`(${n}) `) : !t.startsWith('(');
    return ok ? [] : [`window title '${t}'`];
  },
  async sidekick(p, x) {
    if (x.simulated) return [];                          // Sidekick's answer comes from the server, which a (simulated) state does not change
    const bad = [], panel = p.locator('aside[aria-label="Sidekick"]');
    const before = await panel.locator('.msg.sk').count();
    await panel.locator('.foot input').fill('what needs me today?'); await panel.locator('.foot input').press('Enter');
    const working = panel.locator('[role="status"] .msg.sk');
    for (let i = 0; i < 120 && ((await panel.locator('.msg.sk').count()) <= before || (await working.count())); i++) await sleep(250);
    const said = flat(await panel.locator('.msg.sk').last().innerText());
    if (x.answered) {
      const n = x.waiting.length, dismiss = x.waiting.filter((t) => t.dismissal).length, dec = n - dismiss;
      const want = (dec ? `${dec} approval${dec === 1 ? ' is' : 's are'} waiting for you.` : '') + (dec && dismiss ? ' ' : '') + (dismiss ? `${dismiss} item${dismiss === 1 ? ' needs' : 's need'} dismissal.` : '');
      if (!n && !said.startsWith('Nothing needs you right now')) bad.push(`answered '${said.slice(0, 160)}'`);
      if (n && (!said.includes(want) || NOTHING.test(said))) bad.push(`answered '${said.slice(0, 160)}', expected '${want}'`);
    } else if (NOTHING.test(said) || !CANNOT.test(said)) bad.push(`answered '${said.slice(0, 160)}'`);
    return bad;
  },
};
const badges = async (p, x) => {
  const bad = [];
  for (const name of ['Today', 'Approvals']) {
    const b = await badge(p, name), label = (await nav(p, name).getAttribute('aria-label')) || '';
    if (x.answered) { const want = x.waiting.length ? String(x.waiting.length) : ''; if (b !== want) bad.push(`${name} badge '${b}', expected '${want}'`); }
    else if (!b || /^\d+$/.test(b)) bad.push(`${name} badge '${b}' (label '${label}') while what waits is not known`);
  }
  return bad;
};

const open = {};          // name -> page, opened once
const markers = {};
const keepOpen = async (name, hash, ready) => {
  const p = await tab(name, hash); if (ready) await ready(p);
  markers[name] = { mark: 'open-' + name + '-' + Math.random().toString(36).slice(2), hash: await p.evaluate(() => window.location.hash) };
  await p.evaluate((m) => { window.__openSince = m; }, markers[name].mark);
  open[name] = p; return p;
};
const shot = async (p, label) => { if (evDir) await p.screenshot({ path: path.join(evDir, label.replace(/[^a-z0-9]+/gi, '-').toLowerCase() + '.png') }).catch(() => { }); };

// The pill, the title and the Sidekick panel are three readings of one open tab (Activity with the panel open).
const SHARED = { pill: 'sidekick', title: 'sidekick' };
const pageOf = (n) => open[SHARED[n] || n];
// wait until every open surface shows the change, or the deadline passes; one result per surface, one for its badges, each timed from
// ``since`` (when the app had done it). A surface that shows it later than the promise fails even though it got there.
const stage = async (label, expect, only, since) => {
  const t0 = since ?? Date.now();
  const names = (only || Object.keys(screens)).filter((n) => pageOf(n));
  const x = { waiting: [], decided: [], known: [], answered: true, state: 'ok', simulated: false, ...expect };
  const keys = names.flatMap((n) => (SHARED[n] ? [n] : [n, n + ' badges']));
  const left = new Map(keys.map((k) => [k, ['not read']])); const done = {}; const before = {};
  const started = Date.now();
  const watchOne = async (key) => {
    const isBadge = key.endsWith(' badges'), n = isBadge ? key.slice(0, -7) : key;
    while (Date.now() - started < DEADLINE_MS) {
      let bad; try { bad = await (isBadge ? badges(pageOf(n), x) : screens[n](pageOf(n), x)); } catch (e) { bad = ['could not be read: ' + String(e.message || e).slice(0, 200)]; }
      if (!bad.length) { left.delete(key); done[key] = Math.round((Date.now() - t0) / 100) / 10; return; }
      left.set(key, bad); before[key] = bad.join(' · ').slice(0, 300); await sleep(n === 'sidekick' && !isBadge ? 3000 : 250);
    }
  };
  await Promise.all(keys.map(watchOne));
  for (const key of keys) {
    const asked = key === 'sidekick';                     // Sidekick answers when asked: its answer must be right, it is not timed
    const late = !left.has(key) && !asked && done[key] > BOUND_S;
    const ok = !left.has(key) && !late;
    record(`${label} :: open ${key}`, ok, left.has(key) ? `after ${DEADLINE_MS / 1000} s still: ${left.get(key).join(' · ')}` : late ? `followed after ${done[key]} s, over the ${BOUND_S} s bound; until then: ${before[key] || ''}` : `followed in ${done[key]} s`);
    if (!asked) lags.push({ transition: label, surface: key, seconds: left.has(key) ? null : done[key] });
  }
  for (const n of names) if (left.has(n) || left.has(n + ' badges')) await shot(pageOf(n), `${label} ${n}`);
};

// ── a person who leaves a screen, and comes back after the change ───────────────────────────────────────────────
// in the app's own controls: the menu entry of the destination, then the tab of the screen
const PLACES = { summary: ['Work', 'Summary'], attention: ['Work', 'Attention'], today: ['Today', null] };
const goByClicks = async (p, name) => {
  const [menu, tabName] = PLACES[name];
  await nav(p, menu).click({ timeout: 20000 });
  if (tabName) await p.getByRole('navigation', { name: `${menu} sections` }).getByRole('button', { name: tabName, exact: true }).click({ timeout: 20000 });
};
let away = null;
const goAway = async () => { if (!away) away = await tab('away', '#/overview'); await nav(away, 'Activity').click({ timeout: 20000 }); await away.waitForFunction(() => window.location.hash.startsWith('#/activity'), null, { timeout: 20000 }); await away.evaluate(() => { window.__openSince = 'away'; }); };
const comeBack = async (label, expect) => {
  const x = { waiting: [], decided: [], known: [], answered: true, state: 'ok', simulated: false, ...expect };
  for (const name of Object.keys(PLACES)) {
    await check(`${label} :: ${name} shows the change after the person left and returns (no reload)`, async () => {
      await goByClicks(away, name);
      let bad = ['not read']; const t0 = Date.now();
      while (bad.length && Date.now() - t0 < DEADLINE_MS) { try { bad = await screens[name](away, x); } catch (e) { bad = ['could not be read: ' + String(e.message || e).slice(0, 200)]; } if (bad.length) await sleep(1000); }
      if (bad.length) await shot(away, `${label} return ${name}`);
      assert(!bad.length, `after ${DEADLINE_MS / 1000} s still: ${bad.join(' · ')}`);
      assert((await away.evaluate(() => window.__openSince)) === 'away', 'the page was reloaded');
      return 'shows the change';
    });
    await nav(away, 'Activity').click({ timeout: 20000 });
  }
};

// ── an approval's detail, left open ─────────────────────────────────────────────────────────────────────────────
const detail = async (label, want, since) => {
  const p = open.detail; const t0 = since ?? Date.now(); let bad = ['not read'];
  while (bad.length && Date.now() - t0 < DEADLINE_MS) {
    const all = await content(p), approve = await p.getByRole('button', { name: 'Approve', exact: true }).count();
    const decide = await p.locator('section.content .actions button').count();
    bad = [];
    if (want === 'waiting' && !approve) bad.push('no Approve button on a waiting approval: ' + all.slice(0, 200));
    if (want === 'dismissal' && (approve || !/dismiss/i.test(all))) bad.push((approve ? 'still offers Approve' : 'does not say it needs dismissal') + ': ' + all.slice(0, 200));
    if (want === 'rejected' && (decide || !/rejected|declined|refused|not done|will not/i.test(all))) bad.push((decide ? 'still offers decision buttons' : 'does not say it was rejected') + ': ' + all.slice(0, 200));
    if (want === 'expired' && (decide || !/expired/i.test(all))) bad.push((decide ? 'still offers decision buttons' : 'does not say it expired') + ': ' + all.slice(0, 200));
    if (want === 'unknown' && (!/cannot (tell|confirm|show|be read)|could not be read|did not answer|out of date/i.test(all))) bad.push('does not say that what it shows cannot be confirmed: ' + all.slice(0, 200));
    if (bad.length) await sleep(250);
  }
  const took = Math.round((Date.now() - t0) / 100) / 10, late = !bad.length && since !== undefined && took > BOUND_S;
  record(`${label} :: open approval detail`, !bad.length && !late, bad.length ? `after ${DEADLINE_MS / 1000} s still: ${bad.join(' · ')}` : late ? `followed after ${took} s, over the ${BOUND_S} s bound` : `followed in ${took} s`);
  if (since !== undefined) lags.push({ transition: label, surface: 'approval detail', seconds: bad.length ? null : took });
  if (bad.length) await shot(p, `${label} detail`);
};
const reopenDetail = async (t) => {
  if (open.detail) await open.detail.close();
  const c = await cardOf(t);
  await keepOpen('detail', `#/approvals/${c.source}:${c.id}`, async (p) => { await p.getByRole('heading', { level: 1, name: t }).waitFor({ timeout: 20000 }); });
};
const unmoved = async (name) => {
  const m = markers[name], p = open[name];
  const now = await p.evaluate(() => ({ mark: window.__openSince, hash: window.location.hash }));
  assert(now.mark === m.mark, name + ' was reloaded'); assert(now.hash === m.hash, `${name} moved from ${m.hash} to ${now.hash}`);
};

// ── every link to an approval lands on that approval ────────────────────────────────────────────────────────────
const landsOn = async (p, t, how) => {
  const c = await cardOf(t); let h = '', hash = '';
  for (let i = 0; i < 60; i++) { h = await heading(p); hash = await p.evaluate(() => decodeURIComponent(window.location.hash)); if (h === t && hash === `#/approvals/${c.source}:${c.id}`) return how + ' -> ' + hash; await sleep(500); }
  throw new Error(`${how} lands on ${hash || '(no hash)'} with heading '${h}', expected #/approvals/${c.source}:${c.id} '${t}': ${(await content(p)).slice(0, 200)}`);
};
const landsOnList = async (p, how) => {
  let h = '', hash = '';
  for (let i = 0; i < 60; i++) { h = await heading(p); hash = await p.evaluate(() => window.location.hash); if (h === 'Approvals' && hash.startsWith('#/approvals')) return how + ' -> Approvals'; await sleep(500); }
  throw new Error(`${how} lands on ${hash} with heading '${h}', expected the Approvals screen: ${(await content(p)).slice(0, 200)}`);
};
const goTo = async (p, hash) => { await p.evaluate((h) => { window.location.hash = h; }, hash); await p.waitForFunction((h) => window.location.hash === h, hash, { timeout: 20000 }); await drawn(p); };
const LINK_MS = 30000;                                 // how long a screen may take to settle before a control counts as missing
const press = async (loc, what, say) => {
  try { await loc.first().waitFor({ state: 'visible', timeout: LINK_MS }); } catch { throw new Error('there is no control: ' + what + (say ? ' ' + await say() : '')); }
  await loc.first().click({ timeout: LINK_MS });
};
// poll until a reading settles on what is expected, else say the last thing it read
const settlesOn = async (read, ok, what) => { let last; const t0 = Date.now(); do { last = await read(); if (ok(last)) return last; await sleep(500); } while (Date.now() - t0 < LINK_MS); throw new Error(`${what}: ${String(last).slice(0, 220)}`); };
const OPENS_APPROVAL = /open in approvals|review in approvals|open approval/i;
const links = async (names) => {
  const p = await tab('links', '#/today');
  for (const t of names) {
    const short = t.replace('Install the application ', '').replace(' version 1', '');
    await check(`link :: Approvals list > Review (${short})`, async () => { await goTo(p, '#/approvals'); await press(p.getByRole('button', { name: `Review: ${t}`, exact: true }), 'Review'); return landsOn(p, t, 'Approvals > Review'); });
    await check(`link :: Today item detail opens its approval (${short})`, async () => {
      await goTo(p, '#/today'); await press(p.locator('section.queue .trow').filter({ hasText: t }), 'the Today row');
      const aside = p.locator('aside[aria-label="Item details"]');
      await settlesOn(() => text(aside.locator('h2')), (h) => h.includes(t), 'the detail panel did not show the item');
      await press(aside.getByRole('button', { name: OPENS_APPROVAL }), 'a button in the Today detail that opens the approval; the panel says:', async () => (await text(aside)).slice(0, 260));
      assert(!/comes from a connected product|use the buttons on the item/i.test(await text(aside)), 'the panel of a local approval talks of a connected product or of buttons it does not have: ' + (await text(aside)).slice(0, 200));
      return landsOn(p, t, 'Today detail'); });
    await check(`link :: Attention row button (${short})`, async () => { await goTo(p, '#/attention'); await press(p.locator('section.content .card .row').filter({ hasText: t }).getByRole('button'), 'the Attention row button'); return landsOn(p, t, 'Attention row'); });
    await check(`link :: Summary row button (${short})`, async () => { await goTo(p, '#/overview'); await press(needsCard(p).locator('.row').filter({ hasText: t }).getByRole('button'), 'the Summary row button'); return landsOn(p, t, 'Summary row'); });
    await check(`link :: Dashboards drill-down record (${short})`, async () => {
      await goTo(p, '#/dashboards/portfolio');
      await press(p.locator('section.content button').filter({ hasText: /Waiting for a person/i }), 'the "Waiting for a person" number');
      const drill = p.locator('aside.drill');
      await settlesOn(() => text(drill), (d) => d.includes(t), 'the drill-down did not list the item');
      await press(drill.locator(`button[aria-label^="Open in Approvals: Applications: ${t}"]`), 'a control on the record that opens the approval; the drawer says:', async () => (await text(drill)).slice(0, 220));
      return landsOn(p, t, 'Dashboards record'); });
  }
  await check('link :: Sidekick "Open Approvals"', async () => {
    await goTo(p, '#/today'); await p.keyboard.press('Control+k'); const panel = p.locator('aside[aria-label="Sidekick"]');
    await panel.locator('.foot input').fill('what needs me today?'); await panel.locator('.foot input').press('Enter');
    await panel.getByRole('button', { name: 'Open Approvals', exact: true }).last().click({ timeout: LINK_MS }); return landsOnList(p, 'Sidekick'); });
  await check('link :: the Approvals menu entry (badge)', async () => { await goTo(p, '#/today'); await nav(p, 'Approvals').click(); return landsOnList(p, 'Menu'); });
  await p.close();
};
const toastLink = async (t) => {
  // a fresh tab, so that the toast for what waits is shown unfolded
  const p = await tab('toast', '#/activity');
  await check('link :: notification toast "Open" selects the item, and Today opens that approval', async () => {
    const toasts = p.locator('.toasts'); await toasts.first().waitFor({ timeout: 40000 });
    if (await p.locator('.toasts.folded button').count()) await p.locator('.toasts.folded button').click();
    await press(p.locator('.toasts .toast').filter({ hasText: t }).getByRole('button', { name: 'Open', exact: true }), 'the toast "Open"');
    const aside = p.locator('aside[aria-label="Item details"]');
    await settlesOn(() => text(aside.locator('h2')), (h) => h.includes(t), 'Today did not select the item');
    await press(aside.getByRole('button', { name: OPENS_APPROVAL }), 'a button that opens the approval; the panel says:', async () => (await text(aside)).slice(0, 260));
    return landsOn(p, t, 'Toast > Today'); });
  await p.close();
};
const applicationLink = async () => {
  const p = await tab('application-link', '#/applications/site-notes');
  await check('link :: an application\'s "See what waits for approval"', async () => { await press(p.getByRole('button', { name: 'See what waits for approval', exact: true }), 'the button'); return landsOnList(p, 'Application'); });
  await p.close();
};
// ── screens opened while requests fail ──────────────────────────────────────────────────────────────────────────
const RAW = 'RAW-TRANSPORT-TEXT';                    // what the failing answers carry: no screen may print it
const RAW_WORDS = new RegExp(RAW + '|unexpected token|syntaxerror|is not valid json|did not match the expected pattern|failed to fetch|load failed|the app answered \\d{3}\\.', 'i');
const COULD_NOT = /couldn.t load|could not|cannot (tell|show)|isn.t responding|didn.t accept|out of date|doesn.t provide/i;
const httpFail = (code) => (route) => route.fulfill({ status: code, contentType: 'application/json', body: JSON.stringify({ detail: RAW }) });
const FAILURES = [
  ...[403, 404, 500, 503].map((c) => [String(c), httpFail(c)]),
  ['a body that is not JSON', (route) => route.fulfill({ status: 200, contentType: 'application/json', body: '{' + RAW })],
  ['no connection', (route) => route.abort('connectionrefused')],
];
const FOUR = /^\/api\/(approvals|projects\/[^/]+\/(today|attention|overview))(\/|$)/;       // the four reads the retest forced to fail
const unavailableNow = async (p) => {
  const all = await content(p), bad = [];
  if (/^(today\s*)?loading/i.test(all)) bad.push('still "Loading…"');
  if (NOTHING.test(all)) bad.push('says "nothing": ' + all.match(NOTHING)[0]);
  if (/part of the installed app/i.test(all)) bad.push('says "This screen is part of the installed app."');
  if (RAW_WORDS.test(all)) bad.push('prints the raw error: ' + all.slice(0, 160));
  if (!COULD_NOT.test(all)) bad.push('does not say it could not be loaded: ' + all.slice(0, 160));
  if (!(await p.locator('section.content').getByRole('button', { name: 'Try again', exact: true }).count())) bad.push('offers no way to retry');
  for (const name of ['Today', 'Approvals']) if ((await nav(p, name).count()) && !(await badge(p, name))) bad.push(`the ${name} menu count is gone while an item waits`);
  return bad;
};
const openedWhileFailing = async (label, pattern, handler, wanted, F, pressRetry) => {
  const tabs = {};
  for (const [name, hash] of Object.entries(wanted)) {
    const p = await ctx.newPage(); watch(p, `${label} ${name}`);
    await p.addInitScript((items) => { for (const [k, v] of items) if (window.sessionStorage.getItem(k) === null) window.sessionStorage.setItem(k, v); }, sessionItems);
    await p.route((u) => pattern.test(u.pathname), handler);
    await p.goto(origin + '/' + hash); await p.evaluate(() => { window.__openSince = 'first'; });
    tabs[name] = p;
  }
  const until = async (ms, read) => {
    const left = new Map(Object.keys(tabs).map((n) => [n, ['not read']])); const t0 = Date.now();
    while (left.size && Date.now() - t0 < ms) {
      for (const n of [...left.keys()]) { let bad; try { bad = await read(n, tabs[n]); } catch (e) { bad = ['could not be read: ' + String(e.message || e).slice(0, 200)]; } if (bad.length) left.set(n, bad); else left.delete(n); }
      if (left.size) await sleep(1000);
    }
    return left;
  };
  const failing = await until(FIRSTLOAD_MS, (n, p) => unavailableNow(p));
  for (const [n, p] of Object.entries(tabs)) { record(`opened while failing (${label}) :: ${n} says it could not be loaded and offers a retry`, !failing.has(n), (failing.get(n) || []).join(' · ')); if (failing.has(n)) await shot(p, `first load ${label} ${n}`); }
  for (const p of Object.values(tabs)) await p.unrouteAll({ behavior: 'ignoreErrors' });
  if (pressRetry) for (const p of Object.values(tabs)) { const b = p.locator('section.content').getByRole('button', { name: 'Try again', exact: true }); if (await b.count()) await b.first().click().catch(() => { }); }
  const back = await until(pressRetry ? 6000 : DEADLINE_MS, async (n, p) => {
    if ((await p.evaluate(() => window.__openSince)) !== 'first') return ['the page was reloaded'];
    if (n === 'detail') return (await p.getByRole('button', { name: 'Approve', exact: true }).count()) ? [] : ['no Approve button: ' + (await content(p)).slice(0, 200)];
    return screens[n](p, { waiting: [F], decided: [], known: [], answered: true, state: 'ok', simulated: false });
  });
  for (const [n, p] of Object.entries(tabs)) {
    record(`opened while failing (${label}) :: ${n} recovers ${pressRetry ? 'at once on "Try again"' : 'by itself, without a reload'}`, !back.has(n), (back.get(n) || []).join(' · '));
    await p.close();
  }
};
const signedOut = async (wanted) => {
  for (const [name, hash] of Object.entries(wanted)) {
    const p = await ctx.newPage(); watch(p, `401 ${name}`);
    await p.addInitScript((items) => { for (const [k, v] of items) if (window.sessionStorage.getItem(k) === null) window.sessionStorage.setItem(k, v); }, sessionItems);
    await p.route((u) => FOUR.test(u.pathname), httpFail(401));
    await p.goto(origin + '/' + hash);
    await check(`opened while failing (401) :: ${name} shows the gate's sign-in panel and nothing of the app`, async () => {
      const panel = p.locator('#agentic-signin'); await panel.waitFor({ state: 'visible', timeout: FIRSTLOAD_MS });
      const seen = flat(await p.locator('body').innerText());
      assert(/not signed in/i.test(seen) && /start & open/i.test(seen), 'the panel does not say how to get back in: ' + seen.slice(0, 200));
      assert(!NOTHING.test(seen) && !RAW_WORDS.test(seen), 'the page says more than the panel: ' + seen.slice(0, 200));
      assert(await p.evaluate(() => !!document.querySelector('#root[hidden]')), 'the app is still shown behind the panel');
      return 'sign-in panel';
    });
    await p.close();
  }
};
const firstLoads = async (F) => {
  const c = await cardOf(F.title);
  const wanted = { today: '#/today', attention: '#/attention', summary: '#/overview', approvals: '#/approvals', detail: `#/approvals/${c.source}:${c.id}` };
  faulted = true;
  await signedOut(wanted);
  for (let i = 0; i < FAILURES.length; i += 3) await Promise.all(FAILURES.slice(i, i + 3).map(([label, h]) => openedWhileFailing(label, FOUR, h, wanted, F, false)));
  await openedWhileFailing('500, then "Try again"', FOUR, httpFail(500), wanted, F, true);
  await Promise.all([['what the app offers: 500', httpFail(500)], ['what the app offers: no connection', FAILURES.at(-1)[1]]]
    .map(([label, h]) => openedWhileFailing(label, /^\/api\/desktop$/, h, { approvals: '#/approvals' }, F, false)));
  faulted = false;
};
const cannotTellLinks = async () => {
  const p = await tab('unknown-links', '#/attention');
  await check('link :: Attention "cannot tell" row opens Approvals', async () => { await press(p.locator('section.content .row').filter({ hasText: /I cannot (tell|confirm)/i }).getByRole('button', { name: /open approvals/i }), 'its "Open Approvals" button'); return landsOnList(p, 'Attention cannot-tell row'); });
  await p.close();
};

// ── two approvals with the same title from two agents ───────────────────────────────────────────────────────────
// A screen names the agent that asked by the label the app sends on the card (requester_label: the name the person gave a local agent, an
// operator's token label, or a self-chosen client name marked with its id), else by its recorded id (requested_by). The harness reads that
// label from /api/approvals, never assumes it; two items can be told apart on a screen only when their labels differ.
const says = (t, words) => t.toLowerCase().includes(words.toLowerCase());       // text as drawn: styles may change its case
const shown = (c) => String(c.requester_label || c.requested_by || '');
const asked = (c) => 'asked by ' + shown(c);
// the other twins whose words, if present, would show that a screen is about another agent (a label inside this one's says nothing)
const rivals = (c, all) => all.filter((o) => o !== c && !says(asked(c), asked(o)));
const namesOnly = (t, c, all) => says(t, asked(c)) && rivals(c, all).every((o) => !says(t, asked(o)));
// fails the check when two twins are shown under one name: such rows cannot be told apart, whatever a click then happens to open
const apart = (c, all) => { const same = all.filter((o) => o !== c && shown(o).toLowerCase() === shown(c).toLowerCase());
  assert(shown(c) && !same.length, `the app shows ${same.length + 1} agents' items as "${asked(c)}" (ids ${[c, ...same].map((o) => o.requested_by).join(', ')}): their rows cannot be told apart`); };
// exactly one: .first() of two rows would open one of them by chance
const one = async (loc, what, say) => {
  try { await loc.first().waitFor({ state: 'visible', timeout: LINK_MS }); } catch { throw new Error('there is no control: ' + what + (say ? ' ' + await say() : '')); }
  const n = await loc.count(); assert(n === 1, `${n} match ${what}: they cannot be told apart`); return loc; };
const openedExactly = async (p, c, appId, how, all) => {
  const want = `#/approvals/${c.source}:${c.id}`;
  await settlesOn(() => p.evaluate(() => decodeURIComponent(window.location.hash)), (h) => h === want, `${how} did not open ${want}`);
  await settlesOn(() => content(p), (t) => t.includes(c.title) && namesOnly(t, c, all), `${how}: the detail is not for the one ${c.requested_by} ("${shown(c)}") asked for`);
  const technical = await p.locator('section.content pre.technical').first().textContent({ timeout: LINK_MS });
  assert(new RegExp('"id":\\s*"' + appId + '"').test(technical), `${how}: the opened definition is not ${appId}: ${technical.slice(0, 200)}`);
  return `${how} -> ${want} (${appId}, ${asked(c)}, id ${c.requested_by})`;
};
const identity = async (twins) => {
  const p = await tab('identity', '#/today');
  const all = twins.map((t) => t.card);
  const row = (scope, c) => rivals(c, all).reduce((l, o) => l.filter({ hasNotText: asked(o) }), scope.filter({ hasText: c.title }).filter({ hasText: asked(c) }));
  const none = (what) => async () => `no ${what} says which agent asked, so two rows with the same title cannot be told apart: ` + (await content(p)).slice(0, 260);
  for (const { card: c, appId } of twins) {
    await check(`identity :: Today opens the approval of the agent on its row (${appId})`, async () => {
      apart(c, all); await goTo(p, '#/today'); await press(await one(row(p.locator('section.queue .trow'), c), 'a Today row for that agent', none('Today row')), 'a Today row for that agent');
      const aside = p.locator('aside[aria-label="Item details"]'); await settlesOn(() => text(aside), (t) => namesOnly(t, c, all), 'the panel is not for that agent');
      await press(aside.getByRole('button', { name: OPENS_APPROVAL }), 'a button in the Today detail that opens the approval'); return openedExactly(p, c, appId, 'Today', all); });
    await check(`identity :: Attention opens the approval of the agent on its row (${appId})`, async () => {
      apart(c, all); await goTo(p, '#/attention'); const r = await one(row(p.locator('section.content .card .row'), c), 'an Attention row for that agent', none('Attention row'));
      await press(r.getByRole('button').first(), 'the button on that Attention row'); return openedExactly(p, c, appId, 'Attention', all); });
    await check(`identity :: Summary opens the approval of the agent on its row (${appId})`, async () => {
      apart(c, all); await goTo(p, '#/overview'); const r = await one(row(needsCard(p).locator('.row'), c), 'a Summary row for that agent', none('Summary row'));
      await press(r.getByRole('button').first(), 'the button on that Summary row'); return openedExactly(p, c, appId, 'Summary', all); });
    await check(`identity :: a drill-down record opens the approval of the agent it names (${appId})`, async () => {
      apart(c, all); await goTo(p, '#/dashboards/portfolio'); await press(p.locator('section.content button').filter({ hasText: /Waiting for a person/i }), 'the "Waiting for a person" number');
      // the record's button is named "Open in Approvals: <record>, asked by <label>": the label must END the name, so a longer label does not match
      await press(await one(p.locator(`aside.drill button[aria-label^="Open in Approvals:"][aria-label$=${JSON.stringify(', ' + asked(c))}]`), 'a drill-down record naming that agent', none('record')), 'that drill-down record');
      return openedExactly(p, c, appId, 'Drill-down', all); });
  }
  await p.close();
};
// a screen that has not heard yet still lists an item that was decided in the meantime: its link must lead to THAT item, as it now is
const decidedInTheMeantime = async (c, other, decide) => {
  await check('link :: a Today link to an item decided in the meantime opens that item as it now is, with nothing to decide', async () => {
    const all = [c, other]; apart(c, all);
    const p = await tab('meantime', '#/today');
    const mine = rivals(c, all).reduce((l, o) => l.filter({ hasNotText: asked(o) }), p.locator('section.queue .trow').filter({ hasText: c.title }).filter({ hasText: asked(c) }));
    await press(await one(mine, 'a Today row that names its agent'), 'a Today row that names its agent');
    const aside = p.locator('aside[aria-label="Item details"]');
    await aside.getByRole('button', { name: OPENS_APPROVAL }).first().waitFor({ timeout: LINK_MS });
    const hang = () => new Promise(() => { }); await p.route('**/api/**', hang);          // this tab hears nothing while it happens
    await decide(); await p.unroute('**/api/**', hang);
    await aside.getByRole('button', { name: OPENS_APPROVAL }).first().click({ timeout: 4000 });
    const want = `#/approvals/${c.source}:${c.id}`;
    await settlesOn(() => p.evaluate(() => decodeURIComponent(window.location.hash)), (h) => h === want, 'the stale link did not open ' + want);
    await settlesOn(() => content(p), (t) => namesOnly(t, c, all) && /rejected/i.test(t), 'it does not show the decided item as rejected');
    assert(!(await p.locator('section.content .actions button').count()), 'a decided item still offers a decision');
    assert(namesOnly(await content(p), c, all), 'it shows the other agent\'s item');
    await p.close(); return want + ' -> rejected';
  });
};
const missingLink = async () => {
  await check('link :: a link to an approval that does not exist says so, with the way back, and shows no other', async () => {
    const p = await tab('missing', '#/approvals/writes:mission_000000000000');
    const said = await settlesOn(() => content(p), (t) => /no approval with this address/i.test(t), 'it does not say there is no such approval');
    assert(!RAW_WORDS.test(said) && !/Install the application/.test(said), said.slice(0, 200));
    await press(p.locator('section.content [role="alert"]').getByRole('button', { name: 'All approvals', exact: true }), 'a way back to the list'); const r = await landsOnList(p, 'Missing link'); await p.close(); return r;
  });
};

// ── a window that is hidden, and comes back ─────────────────────────────────────────────────────────────────────
const observers = () => [...new Set(Object.values(open))];
const hiddenWindow = async (agent) => {
  const H = { title: title('Hidden change') };
  for (const p of observers()) await setHidden(p, true);
  await propose(agent, 'hidden-change', 'Hidden change');
  const back = Date.now(); for (const p of observers()) await setHidden(p, false);
  await stage('H1 proposed while hidden, measured from the return to the foreground (emulated)', { waiting: [H] }, undefined, back);
  for (const p of observers()) await setHidden(p, true);
  const decided = await decideWithButton(H.title, 'Reject');
  await check('H2 while still hidden (emulated), the window title follows within the slow poll', async () => {
    let t = ''; while (Date.now() - decided < 45000) { t = await pageOf('title').title(); if (!t.startsWith('(')) return `title cleared ${Math.round((Date.now() - decided) / 100) / 10} s after the decision`; await sleep(500); }
    throw new Error(`45 s after the decision the hidden window's title is still '${t}'`); });
  const again = Date.now(); for (const p of observers()) await setHidden(p, false);
  await stage('H3 rejected while hidden, measured from the return to the foreground (emulated)', { waiting: [], decided: [H.title] }, undefined, again);
};

// ── authority that runs out, a proposal that runs out, and withdrawing one ──────────────────────────────────────
const until = async (read, ok, ms, what) => { const t0 = Date.now(); let v; while (Date.now() - t0 < ms) { v = await read(); if (ok(v)) return Date.now(); await sleep(200); } throw new Error(what + ': ' + JSON.stringify(v).slice(0, 300)); };
const expiries = async (agent) => {
  const S = { title: title('Short lived'), dismissal: true };
  const brief = await connectFor('agent whose authority is short', 45 / 86400);       // a real grant that lasts 45 seconds
  await propose(brief, 'short-lived', 'Short lived'); await reopenDetail(S.title);
  await stage('E1a waiting from an agent whose authority is about to end', { waiting: [{ title: S.title }] }, ['today', 'attention', 'summary', 'approvals', 'dashboards']);
  const ran = await until(async () => (await waitingNow()).find((c) => c.title === S.title), (c) => c?.requires_dismissal === true, 90000, 'the authority did not run out');
  const why = (await cardOf(S.title)).dismissal_reason;
  record('E1 the app marks it dismissal-only because the authority expired', /expired/i.test(why), why);
  await stage('E1 agent authority expired (still connected)', { waiting: [S] }, undefined, ran);
  await detail('E1 agent authority expired (still connected)', 'dismissal', ran);
  const gone = await decideWithButton(S.title, ['Dismiss', 'Reject']);
  await stage('E1b the expired agent\'s item dismissed', { waiting: [], decided: [S.title] }, ['today', 'attention', 'summary', 'approvals', 'dashboards'], gone);

  const W = { title: title('Will expire') };
  await propose(agent, 'will-expire', 'Will expire'); await reopenDetail(W.title);
  await stage('E2a waiting', { waiting: [W] }, ['today', 'attention', 'summary', 'approvals', 'dashboards']);
  const c = await cardOf(W.title);
  // the request's own time limit (a day) is moved to the past in the THROWAWAY profile's store: the app itself then expires it
  const { DatabaseSync } = await import('node:sqlite');
  const file = findStore(home); assert(fs.realpathSync(file).startsWith(fs.realpathSync(home)), 'store outside the throwaway profile');
  const { writeRetrying } = await import('./sqlite_busy.mjs');   // the app has the store open: wait for its lock, never fail on it by chance
  const changed = await writeRetrying(DatabaseSync, file, (db) => db.prepare('UPDATE requests SET expires = ? WHERE id = ?').run(Date.now() / 1000 - 1, c.id).changes);
  const at = Date.now(); assert(Number(changed) === 1, 'the request was not found in the store');
  await stage('E2 proposal expired without a decision', { waiting: [], decided: [W.title] }, undefined, at);
  await detail('E2 proposal expired without a decision', 'expired', at);
  unsupported('E3 an agent withdraws its proposal', 'the product has no way to withdraw a proposal: no gateway capability and no route does it; a proposal ends by a decision, its own expiry, or becomes dismissal-only when its agent\'s authority ends');
  if (open.detail) { await open.detail.close(); delete open.detail; }
};

// ── the retest's own journey: every screen seen empty, then stand on one while the proposal arrives, then visit the others ────────
const journeys = async (agent) => {
  const hashes = { today: '#/today', attention: '#/attention', summary: '#/overview', approvals: '#/approvals' };
  for (const start of Object.keys(hashes)) {
    const p = await tab('journey ' + start, '#/today');
    for (const h of Object.values(hashes)) await goTo(p, h);
    await goTo(p, hashes[start]);
    const A = { title: title('Arrival on ' + start) };
    const at = await propose(agent, 'arrive-' + start, 'Arrival on ' + start);
    const x = { waiting: [A], decided: [], known: [], answered: true, state: 'ok', simulated: false };
    await check(`journey :: standing on ${start} when the proposal arrives, it shows it within ${BOUND_S} s`, async () => {
      let bad = ['not read']; while (bad.length && Date.now() - at < DEADLINE_MS) { bad = await screens[start](p, x); if (bad.length) await sleep(250); }
      const took = Math.round((Date.now() - at) / 100) / 10; lags.push({ transition: 'journey: proposed while standing on ' + start, surface: start, seconds: bad.length ? null : took });
      assert(!bad.length, `after ${DEADLINE_MS / 1000} s still: ${bad.join(' · ')}`); assert(took <= BOUND_S, `${took} s, over the bound`); return took + ' s'; });
    await check(`journey :: then visiting the others without a reload, each shows it (came from ${start})`, async () => {
      for (const other of Object.keys(hashes).filter((n) => n !== start)) {
        if (other === 'approvals') await nav(p, 'Approvals').click(); else await goByClicks(p, other);
        let bad = ['not read']; const t0 = Date.now(); while (bad.length && Date.now() - t0 < DEADLINE_MS) { bad = await screens[other](p, x); if (bad.length) await sleep(250); }
        assert(!bad.length, `${other}: ${bad.join(' · ')}`);
      }
      return 'all show it'; });
    await decideWithButton(A.title, 'Reject');
    await until(waitingNow, (w) => w.length === 0, 30000, 'not cleared');
    await p.close();
  }
};

// ── the run ─────────────────────────────────────────────────────────────────────────────────────────────────────
let ui = { override: !!process.env.AA_UI_DIR, assets: [] };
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
try {
  assert(url, 'the sidecar did not print its launch link:\n' + log.slice(-800).replace(/#lc=\S+/g, '#lc=…'));
  await actor.goto(url); await actor.waitForFunction(() => Object.keys(window.sessionStorage).length > 0, null, { timeout: 60000 }); await drawn(actor);
  sessionItems = await actor.evaluate(() => Object.entries({ ...window.sessionStorage }));
  assert(sessionItems.length, 'no session in the first tab');
  ui.assets = await actor.evaluate(() => [...document.querySelectorAll('script[src],link[rel=stylesheet]')].map((e) => (e.getAttribute('src') || e.getAttribute('href') || '').split('/').pop()));
  if (process.env.AA_UI_DIR) {
    const index = fs.readFileSync(path.join(path.resolve(process.env.AA_UI_DIR), 'index.html'), 'utf8');
    assert(ui.assets.some((a) => /^index-.*\.js$/.test(a) && index.includes(a)), 'AA_UI_DIR was not what the sidecar served: ' + ui.assets);
  }

  // every screen is opened now, while nothing waits, and is not touched again
  await keepOpen('today', '#/today'); await keepOpen('attention', '#/attention'); await keepOpen('summary', '#/overview');
  await keepOpen('approvals', '#/approvals'); await keepOpen('dashboards', '#/dashboards/portfolio');
  await keepOpen('sidekick', '#/activity', async (p) => { await p.keyboard.press('Control+k'); await p.locator('aside[aria-label="Sidekick"].open').waitFor({ timeout: 10000 }); });
  await stage('0 nothing', {});

  const agent = await connect('acceptance agent');
  const A = { title: title('Visit log') }, B = { title: title('Site notes') }, C = { title: title('Late app'), dismissal: true };
  await goAway();                                      // this tab saw the Summary with nothing waiting, and now is elsewhere
  const one = await propose(agent, 'visit-log', 'Visit log');
  await stage('1 one', { waiting: [A] }, undefined, one);
  await comeBack('1 one', { waiting: [A] });
  const two = await propose(agent, 'site-notes', 'Site notes');
  await stage('2 two', { waiting: [A, B] }, undefined, two);
  await reopenDetail(A.title);                          // the person leaves this one's detail open while it is rejected in another tab
  await keepOpen('drill', '#/dashboards/portfolio', async (p) => { await p.locator('section.content button').filter({ hasText: /Waiting for a person/i }).first().click({ timeout: 30000 }); await p.locator('aside.drill table').waitFor({ timeout: 30000 }).catch(() => { }); });
  await stage('2 two, with a drill-down left open', { waiting: [A, B] }, ['drill']);
  await detail('2 two', 'waiting');
  await links([A.title, B.title]);

  await goAway();
  const rejected = await decideWithButton(A.title, 'Reject');
  await Promise.all([stage('3 reject one', { waiting: [B], decided: [A.title] }, undefined, rejected), detail('3 reject one', 'rejected', rejected)]);
  await comeBack('3 reject one', { waiting: [B], decided: [A.title] });
  await goAway();
  const approved = await decideWithButton(B.title, 'Approve');
  await stage('4 approve the other', { waiting: [], decided: [A.title, B.title] }, undefined, approved);
  await comeBack('4 approve the other', { waiting: [], decided: [A.title, B.title] });
  const apps = (await api('GET', '/api/applications')).json.applications.map((a) => a.app_id);
  record('4 approve the other :: the approved application is installed, the rejected one is not', apps.includes('site-notes') && !apps.includes('visit-log'), apps.join(', '));
  await applicationLink();

  const gone = await connect('agent to disconnect'); await propose(gone, 'late-app', 'Late app');
  await reopenDetail(C.title);
  await stage('5a waiting from a second agent', { waiting: [{ title: C.title }], decided: [A.title, B.title] }, ['today', 'attention', 'summary', 'approvals', 'dashboards']);
  const revoked = await revokeAgent(gone.id); const disconnected = Date.now(); assert(revoked.status === 200, 'revoke ' + revoked.status);
  assert((await cardOf(C.title)).requires_dismissal === true, 'the app does not mark it for dismissal');
  await Promise.all([stage('5b agent disconnected', { waiting: [C], decided: [A.title, B.title] }, undefined, disconnected), detail('5b agent disconnected', 'dismissal', disconnected)]);

  breakStore(); const broke = Date.now();
  const said = (await api('GET', '/api/approvals')).json.status.state;
  record('6 unreadable with one waiting :: the app itself answers "stale"', said === 'stale', said);
  await stage('6 unreadable with one waiting (stale)', { answered: false, state: 'stale', known: [C.title] }, undefined, broke);
  await detail('6 unreadable with one waiting (stale)', 'unknown');
  await cannotTellLinks();
  mendStore(); faulted = false;
  await stage('7 recovered', { waiting: [C], decided: [A.title, B.title] }, undefined, Date.now());
  await detail('7 recovered', 'dismissal');

  const dismissed = await decideWithButton(C.title, ['Dismiss', 'Reject']);     // a card nobody can approve: "Dismiss" where a UI says so, else "Reject"
  await stage('8 dismissed', { waiting: [], decided: [A.title, B.title, C.title] }, undefined, dismissed);
  await detail('8 dismissed', 'rejected');
  await open.detail.close(); delete open.detail;

  breakStore(); const broke2 = Date.now();
  const empty = (await api('GET', '/api/approvals')).json.status.state;
  record('9 unreadable with nothing waiting :: the app itself answers "unavailable"', empty === 'unavailable', empty);
  await stage('9 unreadable with nothing waiting (unavailable)', { answered: false, state: 'unavailable' }, undefined, broke2);
  mendStore(); faulted = false;
  await stage('10 recovered', { waiting: [], decided: [A.title, B.title, C.title] }, undefined, Date.now());
  await hiddenWindow(agent);
  await expiries(agent);

  const watching = ['today', 'attention', 'summary', 'approvals', 'dashboards'];
  const status = (state, reason) => ({ state, count: null, authoritative: false, reason, as_of: null, notes: [], cannot_tell: `I cannot tell (${reason})`, dismissals: null });
  const answers = (state, reason) => (route) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ waiting: [], recent: [], problems: [reason], status: status(state, reason) }) });
  const simulated = [
    ['11 forbidden', 'forbidden', '**/api/approvals', answers('forbidden', 'approvals are shown only to the person at the app')],
    ['12 unsupported', 'unsupported', '**/api/approvals', answers('unsupported', 'no pending reader for this deployment')],
    ['13 the approvals route fails', 'unavailable', '**/api/approvals', (route) => route.fulfill({ status: 500, contentType: 'application/json', body: '{"detail":"broken"}' })],
    ['14 the app cannot be reached', 'unavailable', '**/api/**', (route) => route.abort('connectionrefused')],
  ];
  for (const [label, state, pattern, handler] of simulated) {
    faulted = true;
    for (const n of watching) await open[n].route(pattern, handler);
    await stage(`${label} (simulated)`, { answered: false, state, simulated: true }, watching, Date.now());
    for (const n of watching) await open[n].unroute(pattern, handler);
    await stage(`${label}, then recovered`, { waiting: [], decided: [A.title, B.title, C.title] }, watching, Date.now());
    faulted = false;
  }

  await check('no screen was reloaded or moved during the whole run', async () => { for (const n of Object.keys(open)) await unmoved(n); return Object.keys(open).join(', '); });
  // two agents, two applications, one title
  const second = await connect('second acceptance agent');
  await propose(agent, 'twin-first', 'Twin log'); await propose(second, 'twin-second', 'Twin log');
  const both = (await waitingNow()).filter((c) => c.title === title('Twin log'));
  const twins = [{ card: both.find((c) => c.requested_by === agent.id), appId: 'twin-first' }, { card: both.find((c) => c.requested_by === second.id), appId: 'twin-second' }];
  record('identity :: the app holds two waiting items with one title, from two agents, with different ids', both.length === 2 && twins.every((t) => t.card) && twins[0].card.id !== twins[1].card.id, JSON.stringify(both.map((c) => [c.id, c.requested_by, c.requester_label || ''])));
  await stage('T two items with one title, from two agents', { waiting: [{ title: title('Twin log') }, { title: title('Twin log') }] }, ['today', 'attention', 'summary', 'approvals', 'dashboards']);
  await identity(twins);
  await decidedInTheMeantime(twins[0].card, twins[1].card, () => decideWithButton(title('Twin log'), 'Reject', agent.id));
  faulted = true; await missingLink(); faulted = false;
  if ((await waitingNow()).length === 2) await decideWithButton(title('Twin log'), 'Reject', agent.id);
  await decideWithButton(title('Twin log'), 'Reject', second.id);
  await until(waitingNow, (w) => w.length === 0, 30000, 'the twins were not cleared');
  await journeys(agent);
  await propose(agent, 'toast-app', 'Toast app'); await toastLink(title('Toast app')); await decideWithButton(title('Toast app'), 'Reject');
  await until(waitingNow, (w) => w.length === 0, 30000, 'not cleared');

  await propose(agent, 'first-load', 'First load');
  await firstLoads({ title: title('First load') });

  await check('no console error outside the stages with a fault', async () => { assert(consoleErrors.length === 0, [...new Set(consoleErrors)].slice(0, 8).join('; ')); return 'none'; });
  await check('no uncaught page error in any tab', async () => { assert(pageErrors.length === 0, pageErrors.join('; ')); return 'none'; });
} catch (e) { record('the run stopped', false, (String(e && e.stack || e).replace(/#lc=\S+/g, '#lc=…').slice(0, 600) + await whereWeWere(ctx, log).catch(() => '')).slice(0, 2400)); }
finally {
  try { mendStore(); } catch { }
  await browser.close().catch(() => { });
  try { proc.stdin.end(); } catch { }
  await sleep(800); try { proc.kill(); } catch { }       // this run's own sidecar, by its own handle
  try { fs.rmSync(home, { recursive: true, force: true }); } catch { }
}
// the app's own output (its server log), kept with the evidence; a sign-in link's secret is cut out. A failed run prints its tail.
const serverLog = log.replace(/#lc=[A-Za-z0-9_-]+/g, '#lc=…');
if (evDir) fs.writeFileSync(path.join(evDir, 'sidecar.log'), serverLog);
if (results.some((r) => r.status === 'FAIL')) console.log('--- the app\'s log, last 80 lines ---\n' + serverLog.split(/\r?\n/).slice(-80).join('\n'));
const failed = results.filter((r) => r.status === 'FAIL'), skipped = results.filter((r) => r.status === 'UNSUPPORTED');
const timed = lags.filter((l) => l.seconds !== null).map((l) => l.seconds).sort((a, b) => a - b);
const latency = { bound_s: BOUND_S, measured: timed.length, never_followed: lags.length - timed.length, median_s: timed[Math.floor(timed.length / 2)] ?? null, p95_s: timed[Math.floor(timed.length * 0.95)] ?? null, max_s: timed.at(-1) ?? null,
  by_surface: Object.fromEntries([...new Set(lags.map((l) => l.surface))].map((n) => { const v = lags.filter((l) => l.surface === n); const t = v.filter((l) => l.seconds !== null).map((l) => l.seconds); return [n, { transitions: v.length, followed: t.length, max_s: t.length ? Math.max(...t) : null }]; })),
  rows: lags };
const out = { browser: BROWSER, stage_deadline_s: DEADLINE_MS / 1000, ui, passed: results.length - failed.length - skipped.length, failed: failed.length, unsupported: skipped.length, latency, results, console_errors_outside_faults: consoleErrors, agent_states: agentStates };
if (outFile) fs.writeFileSync(outFile, JSON.stringify(out, null, 1));
if (evDir) fs.writeFileSync(path.join(evDir, 'open_screens_ui_evidence.json'), JSON.stringify(out, null, 1));
console.log('latency by surface (max seconds): ' + Object.entries(latency.by_surface).map(([n, v]) => `${n} ${v.max_s ?? 'never'}${v.followed < v.transitions ? ` (${v.transitions - v.followed} never)` : ''}`).join(', '));
console.log(`${out.passed} passed, ${out.failed} failed, ${out.unsupported} unsupported (${BROWSER}${ui.override ? ', UI OVERRIDE: not the pinned bundle' : ''})`);
process.exit(failed.length ? 1 : 0);
