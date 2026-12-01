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
// Nothing here waits a fixed time and then judges: every read polls for the settled state until its deadline, because a slow machine may show
// a loading line for many seconds before the answer.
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
const FIRSTLOAD_MS = Number(process.env.AA_FIRSTLOAD_DEADLINE_S || 25) * 1000;
const results = []; const lags = [];
if (evDir) fs.mkdirSync(evDir, { recursive: true });
const record = (name, ok, detail) => { results.push({ name, status: ok ? 'PASS' : 'FAIL', detail: String(detail ?? '').slice(0, 700) }); console.log((ok ? 'PASS  ' : 'FAIL  ') + name + (ok ? '' : '  | ' + String(detail).slice(0, 400))); };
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
const proc = spawn(side, ['serve', '--exit-on-stdin-eof'], { env, stdio: ['pipe', 'pipe', 'pipe'] });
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
  let j = null; try { j = await x.json(); } catch { } return { status: x.status, json: j }; }, [method, route, body]);
let sessionItems = [];
// A new tab with the same session (what "duplicate tab" does): the app keeps its session per tab.
const tab = async (who, hash) => {
  const p = await ctx.newPage(); watch(p, who);
  await p.addInitScript((items) => { for (const [k, v] of items) if (window.sessionStorage.getItem(k) === null) window.sessionStorage.setItem(k, v); }, sessionItems);
  await p.goto(origin + '/' + hash); await p.waitForLoadState('networkidle', { timeout: 5000 }).catch(() => { });
  return p;
};
const nav = (p, name) => p.locator('nav[aria-label="Primary"] button, nav[aria-label="Settings"] button').filter({ hasText: new RegExp('^\\s*[^A-Za-z]*' + name + '(?![A-Za-z])') }).first();
const settle = async (p, ms = 400) => { await p.waitForLoadState('networkidle', { timeout: 1500 }).catch(() => { }); await p.waitForTimeout(ms); };
const flat = (t) => String(t || '').replace(/\s+/g, ' ').trim();
const text = async (loc) => ((await loc.count()) ? flat(await loc.first().innerText()) : '');
const heading = (p) => text(p.locator('section.content h1'));

const definition = (id, name) => ({ schema: 'aos.app-definition/v1', id, name, version: 1, summary: name + ' for the acceptance run.', capabilities: [],
  state: { collections: [{ name: 'notes', max_records: 50, fields: [{ name: 'text', type: 'text', required: true }] }] },
  views: [{ id: 'main', title: name, blocks: [{ type: 'records', collection: 'notes', columns: ['text'] }, { type: 'approvals' }] }] });
let keyN = 0;
const connect = async (label) => { const r = await api('POST', '/api/local-agents', { name: label, grants: ['apps.use', 'apps.install'], days: 30 });
  assert(r.status === 200, 'connect: ' + JSON.stringify(r.json)); return { id: r.json.agent.id, token: fs.readFileSync(r.json.token_file, 'utf8').trim() }; };
const propose = async (a, id, name) => { const x = await fetch(origin + '/api/agent-gateway/capabilities/apps.request_install/invoke', { method: 'POST',
  headers: { 'content-type': 'application/json', authorization: 'Bearer ' + a.token }, body: JSON.stringify({ definition: definition(id, name), idempotency_key: 'open-ui-' + (++keyN).toString().padStart(6, '0') }) });
  const j = await x.json(); assert(x.status === 200 && j.status === 'ok', 'propose ' + name + ': ' + JSON.stringify(j).slice(0, 300)); };
const title = (name) => `Install the application ${name} version 1`;
const waitingNow = async () => (await api('GET', '/api/approvals')).json.waiting;
const cardOf = async (t) => { const c = (await waitingNow()).find((x) => x.title === t); assert(c, 'not waiting in the app: ' + t); return c; };
const decideWithButton = async (t, button) => {
  await nav(actor, 'Approvals').click(); await settle(actor, 700);
  await actor.getByRole('button', { name: `Review: ${t}`, exact: true }).click({ timeout: 20000 }); await settle(actor, 700);
  const names = [].concat(button); await actor.locator('section.content .actions button').first().waitFor({ timeout: 10000 });
  for (const n of names) { const b = actor.getByRole('button', { name: n, exact: true }); if (await b.count()) { await b.click(); await settle(actor, 1500); return; } }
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
const NOTHING = /nothing needs (you|a person)|no items need you|nothing is waiting\.|nothing is waiting for a decision|(?<!\d)0 item\(s\) waiting|waiting for a person\s+0(?!\d)|nothing needs a person/i;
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
      const n = x.waiting.length, s = all.match(/(\d+) item\(s\) waiting for a person/), tile = all.match(/Waiting for a person\s*(\d+)/);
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

// wait until every open screen shows the stage, or the deadline passes; one result per screen, one for its badges
const stage = async (label, expect, only) => {
  const names = (only || Object.keys(screens)).filter((n) => open[n]);
  const x = { waiting: [], decided: [], known: [], answered: true, state: 'ok', simulated: false, ...expect };
  const left = new Map(); for (const n of names) { left.set(n, ['not read']); left.set(n + ' badges', ['not read']); }
  const t0 = Date.now(); const done = {};
  while (left.size && Date.now() - t0 < DEADLINE_MS) {
    for (const key of [...left.keys()]) {
      const isBadge = key.endsWith(' badges'), n = isBadge ? key.slice(0, -7) : key;
      let bad; try { bad = await (isBadge ? badges(open[n], x) : screens[n](open[n], x)); } catch (e) { bad = ['could not be read: ' + String(e.message || e).slice(0, 200)]; }
      if (bad.length) left.set(key, bad); else { left.delete(key); done[key] = Math.round((Date.now() - t0) / 100) / 10; }
    }
    if (left.size) await sleep(names.length === 1 && names[0] === 'sidekick' ? 4000 : 1000);
  }
  for (const key of [...names.flatMap((n) => [n, n + ' badges'])]) {
    const ok = !left.has(key);
    record(`${label} :: open ${key}`, ok, ok ? `followed in ${done[key]} s` : `after ${DEADLINE_MS / 1000} s still: ${left.get(key).join(' · ')}`);
    if (ok) lags.push({ stage: label, screen: key, seconds: done[key] });
  }
  for (const n of names) if (left.has(n) || left.has(n + ' badges')) await shot(open[n], `${label} ${n}`);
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
const detail = async (label, want) => {
  const p = open.detail; const t0 = Date.now(); let bad = ['not read'];
  while (bad.length && Date.now() - t0 < DEADLINE_MS) {
    const all = await content(p), approve = await p.getByRole('button', { name: 'Approve', exact: true }).count();
    const decide = await p.locator('section.content .actions button').count();
    bad = [];
    if (want === 'waiting' && !approve) bad.push('no Approve button on a waiting approval: ' + all.slice(0, 200));
    if (want === 'dismissal' && (approve || !/dismiss/i.test(all))) bad.push((approve ? 'still offers Approve' : 'does not say it needs dismissal') + ': ' + all.slice(0, 200));
    if (want === 'rejected' && (decide || !/rejected|declined|refused|not done|will not/i.test(all))) bad.push((decide ? 'still offers decision buttons' : 'does not say it was rejected') + ': ' + all.slice(0, 200));
    if (want === 'unknown' && (!/cannot (tell|confirm|show|be read)|could not be read|did not answer|out of date/i.test(all))) bad.push('does not say that what it shows cannot be confirmed: ' + all.slice(0, 200));
    if (bad.length) await sleep(1000);
  }
  record(`${label} :: open approval detail`, !bad.length, bad.length ? `after ${DEADLINE_MS / 1000} s still: ${bad.join(' · ')}` : `followed in ${Math.round((Date.now() - t0) / 100) / 10} s`);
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
const goTo = async (p, hash) => { await p.evaluate((h) => { window.location.hash = h; }, hash); await settle(p, 900); };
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
      await press(drill.getByRole('button', { name: `Open in Approvals: Applications: ${t}`, exact: true }), 'a control on the record that opens the approval; the drawer says:', async () => (await text(drill)).slice(0, 220));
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

// ── the run ─────────────────────────────────────────────────────────────────────────────────────────────────────
let ui = { override: !!process.env.AA_UI_DIR, assets: [] };
try {
  assert(url, 'the sidecar did not print its launch link:\n' + log.slice(-800).replace(/#lc=\S+/g, '#lc=…'));
  await actor.goto(url); await actor.waitForLoadState('networkidle'); await settle(actor, 1500);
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
  await propose(agent, 'visit-log', 'Visit log');
  await stage('1 one', { waiting: [A] });
  await comeBack('1 one', { waiting: [A] });
  await propose(agent, 'site-notes', 'Site notes');
  await reopenDetail(A.title);                          // the person leaves this one's detail open while it is rejected in another tab
  await stage('2 two', { waiting: [A, B] });
  await detail('2 two', 'waiting');
  await links([A.title, B.title]);
  await toastLink(A.title);

  await goAway();
  await decideWithButton(A.title, 'Reject');
  await stage('3 reject one', { waiting: [B], decided: [A.title] });
  await comeBack('3 reject one', { waiting: [B], decided: [A.title] });
  await detail('3 reject one', 'rejected');
  await goAway();
  await decideWithButton(B.title, 'Approve');
  await stage('4 approve the other', { waiting: [], decided: [A.title, B.title] });
  await comeBack('4 approve the other', { waiting: [], decided: [A.title, B.title] });
  const apps = (await api('GET', '/api/applications')).json.applications.map((a) => a.app_id);
  record('4 approve the other :: the approved application is installed, the rejected one is not', apps.includes('site-notes') && !apps.includes('visit-log'), apps.join(', '));
  await applicationLink();

  const gone = await connect('agent to disconnect'); await propose(gone, 'late-app', 'Late app');
  await reopenDetail(C.title);
  await stage('5a waiting from a second agent', { waiting: [{ title: C.title }], decided: [A.title, B.title] }, ['today', 'attention', 'summary', 'approvals', 'dashboards']);
  const revoked = await api('POST', `/api/local-agents/${gone.id}/revoke`, {}); assert(revoked.status === 200, 'revoke ' + revoked.status);
  assert((await cardOf(C.title)).requires_dismissal === true, 'the app does not mark it for dismissal');
  await stage('5b agent disconnected', { waiting: [C], decided: [A.title, B.title] });
  await detail('5b agent disconnected', 'dismissal');

  breakStore();
  const said = (await api('GET', '/api/approvals')).json.status.state;
  record('6 unreadable with one waiting :: the app itself answers "stale"', said === 'stale', said);
  await stage('6 unreadable with one waiting (stale)', { answered: false, state: 'stale', known: [C.title] });
  await detail('6 unreadable with one waiting (stale)', 'unknown');
  await cannotTellLinks();
  mendStore(); faulted = false;
  await stage('7 recovered', { waiting: [C], decided: [A.title, B.title] });
  await detail('7 recovered', 'dismissal');

  await decideWithButton(C.title, ['Dismiss', 'Reject']);     // a card nobody can approve: "Dismiss" where the UI says so, "Reject" in a UI that does not
  await stage('8 dismissed', { waiting: [], decided: [A.title, B.title, C.title] });
  await detail('8 dismissed', 'rejected');
  await open.detail.close(); delete open.detail;

  breakStore();
  const empty = (await api('GET', '/api/approvals')).json.status.state;
  record('9 unreadable with nothing waiting :: the app itself answers "unavailable"', empty === 'unavailable', empty);
  await stage('9 unreadable with nothing waiting (unavailable)', { answered: false, state: 'unavailable' });
  mendStore(); faulted = false;
  await stage('10 recovered', { waiting: [], decided: [A.title, B.title, C.title] });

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
    await stage(`${label} (simulated)`, { answered: false, state, simulated: true }, watching);
    for (const n of watching) await open[n].unroute(pattern, handler);
    await stage(`${label}, then recovered`, { waiting: [], decided: [A.title, B.title, C.title] }, watching);
    faulted = false;
  }

  await check('no screen was reloaded or moved during the whole run', async () => { for (const n of Object.keys(open)) await unmoved(n); return Object.keys(open).join(', '); });
  await propose(agent, 'first-load', 'First load');
  await firstLoads({ title: title('First load') });

  await check('no console error outside the stages with a fault', async () => { assert(consoleErrors.length === 0, [...new Set(consoleErrors)].slice(0, 8).join('; ')); return 'none'; });
  await check('no uncaught page error in any tab', async () => { assert(pageErrors.length === 0, pageErrors.join('; ')); return 'none'; });
} catch (e) { record('the run stopped', false, String(e && e.stack || e).replace(/#lc=\S+/g, '#lc=…')); }
finally {
  try { mendStore(); } catch { }
  await browser.close().catch(() => { });
  try { proc.stdin.end(); } catch { }
  await sleep(800); try { proc.kill(); } catch { }       // this run's own sidecar, by its own handle
  try { fs.rmSync(home, { recursive: true, force: true }); } catch { }
}
const failed = results.filter((r) => r.status !== 'PASS');
const out = { browser: BROWSER, stage_deadline_s: DEADLINE_MS / 1000, ui, passed: results.length - failed.length, failed: failed.length, results, lags, console_errors_outside_faults: consoleErrors };
if (outFile) fs.writeFileSync(outFile, JSON.stringify(out, null, 1));
if (evDir) fs.writeFileSync(path.join(evDir, 'open_screens_ui_evidence.json'), JSON.stringify(out, null, 1));
console.log(`${out.passed} passed, ${out.failed} failed (${BROWSER}${ui.override ? ', UI OVERRIDE: not the pinned bundle' : ''})`);
process.exit(failed.length ? 1 : 0);
