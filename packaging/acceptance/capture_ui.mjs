// The saved notes and reminders behind Quick Capture, in a REAL browser against a REAL sidecar (agentic-os #995: capture.db):
//
//   node capture_ui.mjs <path to redevops-sidecar | "python packaging/sidecar_main.py"> <result.json> [<directory for screenshots and evidence>]
//   needs: playwright resolvable from $PW_ROOT, Chromium (AA_BROWSER=webkit for WebKit), node 22.13 or later (node:sqlite). Optional AA_UI_DIR=<a built UI>: the run then says ui.override = true.
//
// C1  a reminder that is due, saved by a person, is in Today's FIRST answer after the service is restarted (the page is opened once, never reloaded)
// C2  the saved notes become unreadable while Today is open: a note that cannot be saved is NOT shown as saved, its words stay in the box, and the app's sentence is shown
// C3  Today says, in the owner's words, that reminder status is unavailable, in one line that cannot be dismissed, and its headline is no all-clear
// C4  the notes become readable again and the person retries with the words still in the box: it is saved and the line goes, without a reload
// The damage is real: the file of a throwaway profile is cut to nothing while the service holds it open, and put back byte for byte. No step waits a fixed time and then judges.
import { createRequire } from 'node:module';
import { spawn } from 'node:child_process';
import os from 'node:os'; import fs from 'node:fs'; import path from 'node:path';
const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
let pw; try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
const BROWSER = process.env.AA_BROWSER === 'webkit' ? 'webkit' : 'chromium';
const { DatabaseSync } = await import('node:sqlite');
const [sideArg, outFile, evDir] = process.argv.slice(2);
const results = []; const lags = []; const firstAnswers = [];
if (evDir) fs.mkdirSync(evDir, { recursive: true });
const check = async (name, fn) => { const t = Date.now(); try { const d = await fn(); results.push({ name, status: 'PASS', detail: String(d ?? '').slice(0, 300), ms: Date.now() - t }); console.log('PASS  ' + name); }
  catch (e) { results.push({ name, status: 'FAIL', detail: String(e && e.message || e).slice(0, 900), ms: Date.now() - t }); console.log('FAIL  ' + name + '  | ' + String(e && e.message || e).slice(0, 500)); } };
const assert = (c, m) => { if (!c) throw new Error(m); };
const nap = (ms) => new Promise((r) => setTimeout(r, ms));
const until = async (cond, limit = 20000, every = 100) => { const end = Date.now() + limit; for (;;) { if (await cond().catch(() => false)) return true; if (Date.now() > end) return false; await nap(every); } };
const UNAVAILABLE = 'Reminder status unavailable — saved notes could not be read.';

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'aa-capture-'));
const port = 29500 + Math.floor(Math.random() * 90);
const env = { PATH: process.env.PATH, HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'Local'), APPDATA: path.join(home, 'AppData'), XDG_STATE_HOME: path.join(home, 'state'),
  XDG_DATA_HOME: path.join(home, 'share'), TMPDIR: process.env.TMPDIR || os.tmpdir(), TEMP: process.env.TEMP || os.tmpdir(), TMP: process.env.TMP || os.tmpdir(),
  SYSTEMROOT: process.env.SYSTEMROOT || '', LANG: 'C.UTF-8', PROJECTS_PORT: String(port) };
if (process.env.PYTHONPATH) env.PYTHONPATH = process.env.PYTHONPATH;
if (process.env.AA_UI_DIR) env.PROJECTS_UI_DIR = path.resolve(process.env.AA_UI_DIR);
const launchOf = (side, args) => { const words = fs.existsSync(side) ? [side] : side.split(' '); return [words[0], [...words.slice(1), ...args]]; };
let proc = null; let log = '';
const HERE = path.dirname(new URL(import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1'));
const startService = async (command = sideArg) => {
  log = ''; proc = spawn(...launchOf(command, ['serve', '--exit-on-stdin-eof']), { env, stdio: ['pipe', 'pipe', 'pipe'] });
  proc.stdout.on('data', (d) => log += d); proc.stderr.on('data', (d) => log += d);
  let url; for (let i = 0; i < 300 && !url && proc.exitCode === null; i++) { await nap(200); const m = log.match(/https?:\/\/127\.0\.0\.1:\d+\/#lc=[A-Za-z0-9_-]+/); if (m) url = m[0]; }
  assert(url, 'the service did not print its address:\n' + log.replace(/#lc=\S+/g, '#lc=…').slice(-800));
  return url;
};
const stopService = async () => { try { proc.stdin.end(); } catch { } await Promise.race([new Promise((r) => proc.once('exit', r)), nap(8000)]); try { proc.kill(); } catch { } };

const engine = pw[BROWSER];
const browser = await engine.launch();
const pageErrors = [];
const find = (name) => { const hits = []; const walk = (d) => { for (const e of fs.readdirSync(d, { withFileTypes: true })) { const f = path.join(d, e.name); if (e.isDirectory()) walk(f); else if (e.name === name) hits.push(f); } }; walk(home); assert(hits.length === 1, `expected one ${name} under the profile, found ${hits.length}`); return hits[0]; };
const body = async (pg) => ((await pg.locator('body').innerText({ timeout: 3000 }).catch(() => '')) || '').replace(/\s+/g, ' ').trim();
const shot = async (pg, label) => { if (evDir) await pg.screenshot({ path: path.join(evDir, label.replace(/[^a-z0-9]+/gi, '-').toLowerCase() + '.png') }).catch(() => { }); };
const WORDS = 'Remind me to call John tomorrow at 15:30';   // a time of day: the reminder must be set for it, not for 09:00 (Linux audit M3)
let ctx = null, p = null, firstFeeds = [], loads = 0, drawnLoads = 0;
let label = 'A';
const openToday = async (url, which = 'A') => {
  label = which;
  ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  p = await ctx.newPage(); firstFeeds = []; loads = 0;
  p.on('load', () => { loads += 1; });
  p.on('pageerror', (e) => pageErrors.push(String(e).slice(0, 200)));
  p.on('response', async (r) => { if (/\/api\/projects\/[^/]+\/today$/.test(new URL(r.url()).pathname)) { try { const j = await r.json(); firstFeeds.push(j); if (firstFeeds.length === 1) firstAnswers.push({ window: label, state: (j.captures || {}).state ?? '(none)', items: (j.items || []).length, headline: j.headline }); } catch { } } });
  await p.goto(url);
  assert(await until(async () => (await p.locator('section.content h1').count()) > 0, 30000), 'Today never drew: ' + (await body(p)).slice(0, 300));
  drawnLoads = loads;
};
const api = (method, route, payload) => p.evaluate(async ([m, r, b]) => { const x = await fetch(r, { method: m, headers: { 'content-type': 'application/json' }, body: b === undefined ? undefined : JSON.stringify(b) });
  let j = null; try { j = await x.json(); } catch { } return { status: x.status, json: j }; }, [method, route, payload]);

let ui = { override: !!process.env.AA_UI_DIR, assets: [] };
let restore = null;
try {
  let url = await startService();
  await openToday(url);
  ui.assets = await p.evaluate(() => [...document.querySelectorAll('script[src],link[rel=stylesheet]')].map((e) => (e.getAttribute('src') || e.getAttribute('href') || '').split('/').pop()));
  const box = () => p.getByLabel('Quick capture');
  assert(await until(async () => (await box().count()) === 1, 30000), 'there is no Quick capture box on a healthy installation: ' + (await body(p)).slice(0, 300));

  await check('C0 a healthy installation: the box is there, a reminder is saved and acknowledged, and no line says the notes cannot be read', async () => {
    const typedOn = new Date(); typedOn.setHours(12, 0, 0, 0); typedOn.setDate(typedOn.getDate() + 1);   // tomorrow's calendar date, as typed
    await box().fill(WORDS); await p.getByRole('button', { name: 'Capture' }).click();
    assert(await until(async () => /Reminder set for/.test(await body(p))), 'the reminder was not acknowledged: ' + (await body(p)).slice(0, 300));
    assert((await p.getByTestId('captures-unavailable').count()) === 0, 'a warning is shown on a healthy installation');
    const saved = (await api('GET', '/api/projects/main/capture')).json;
    assert(Array.isArray(saved) && saved.some((c) => /call John/i.test(c.content)), 'the note is not in the saved list: ' + JSON.stringify(saved).slice(0, 200));
    // the time typed is the time set, on the clock of the browser that typed it (this machine's): tomorrow, 15:30
    const due = (saved.find((c) => /call John/i.test(c.content)).routing || {}).due;
    const at = new Date((due || 0) * 1000);
    assert(at.getHours() === 15 && at.getMinutes() === 30 && at.toDateString() === typedOn.toDateString(), 'the reminder is not set for tomorrow at 15:30: ' + at.toString());
    return 'saved for ' + at.toString();
  });
  await ctx.close();

  await check('C1 the service is restarted: a saved reminder that is due is in the FIRST Today the new page draws, and the headline counts it; the page is never reloaded', async () => {
    await stopService();
    const db = new DatabaseSync(find('capture.db'));
    const rows = db.prepare('SELECT rowid, doc FROM captures').all();
    assert(rows.length === 1, 'expected one saved note, found ' + rows.length);
    const doc = JSON.parse(rows[0].doc); const past = Math.floor(Date.now() / 1000) - 60;
    for (const holder of [doc.routing, doc.suggested_action, doc.classification]) if (holder && 'due' in holder) holder.due = past;
    db.prepare('UPDATE captures SET doc = ? WHERE rowid = ?').run(JSON.stringify(doc), rows[0].rowid); db.close();   // the reminder is due now (it was set for tomorrow)
    url = await startService();
    await openToday(url);
    assert(await until(async () => /call John/i.test(await body(p))), 'the due reminder is not in Today on the first load: ' + (await body(p)).slice(0, 400));
    const first = firstFeeds[0];
    assert(first && first.items.some((i) => /call John/i.test(i.user_title || '')), 'the first answer of the app did not carry the reminder (its captures.state was "' + ((first || {}).captures || {}).state + '", items: ' + ((first || {}).items || []).length + ', headline: "' + (first || {}).headline + '"): ' + JSON.stringify((first || {}).items || []).slice(0, 200));
    const h = (await p.locator('section.content h1').first().innerText()).trim();
    assert(!/nothing needs you/i.test(h) && /\b1 thing needs your decision/i.test(h), 'the headline says: ' + h);
    assert(loads === drawnLoads, 'the page was loaded again');
    await shot(p, 'c1-due-reminder-after-restart');
    return h;
  });

  await check('C2 the saved notes become unreadable while Today is open: a note that cannot be saved is not shown as saved, its words stay in the box, and the app\'s sentence is shown', async () => {
    const f = find('capture.db'); const original = fs.readFileSync(f);
    const fd = fs.openSync(f, 'r+'); try { fs.ftruncateSync(fd, 0); } finally { fs.closeSync(fd); }
    restore = () => { const w = fs.openSync(f, 'r+'); try { fs.writeSync(w, original, 0, original.length, 0); } finally { fs.closeSync(w); } };
    const draft = 'Remind me to send the invoice to Maria tomorrow';
    await box().fill(draft);
    const answered = p.waitForResponse((r) => /\/capture$/.test(new URL(r.url()).pathname) && r.request().method() === 'POST', { timeout: 20000 });
    await p.getByRole('button', { name: 'Capture' }).click();
    const resp = await answered; const j = await resp.json().catch(() => ({}));
    assert(resp.status() === 503 && (j.detail || {}).error === 'capture_unavailable', 'the app answered ' + resp.status() + ' ' + JSON.stringify(j).slice(0, 200));
    assert(await until(async () => (await p.getByTestId('capture-unavailable').count()) + (await p.getByText(/^Not saved\./).count()) >= 1), 'nothing says the note was not saved: ' + (await body(p)).slice(0, 300));
    const t = await body(p);
    assert(!/Reminder set for|Saved to Intake|Linked to/.test(t), 'the failed note is shown as saved: ' + t.slice(0, 300));
    assert((await box().inputValue()) === draft, 'the words are not in the box any more: "' + (await box().inputValue().catch(() => '(no box)')) + '"');
    assert(t.includes(j.detail.detail), 'the app\'s sentence is not shown: ' + j.detail.detail);
    // the app must not keep, in memory, a note it could not save: it would be listed, called a duplicate on the retry, and lost at the next restart
    const listed = (await api('GET', '/api/projects/main/capture')).json;
    assert(!(Array.isArray(listed) && listed.some((c) => /invoice to Maria/i.test(c.content))), 'the app lists the note it could not save (' + listed.length + ' notes listed): a retry is then called a duplicate and the note is lost at the next restart');
    await shot(p, 'c2-not-saved');
    return j.detail.detail;
  });

  await check('C3 Today says, in the owner\'s words and in one line that cannot be dismissed, that reminder status is unavailable, and the headline is no all-clear', async () => {
    const r = await (async () => { const t0 = Date.now(); const ok = await until(async () => (await p.getByTestId('captures-unavailable').count()) === 1, 15000); lags.push({ label: 'C3 line appears', seconds: Math.round((Date.now() - t0) / 100) / 10, within_bound: ok }); return ok; })();
    assert(r, 'Today never said it cannot read the notes: ' + (await body(p)).slice(0, 300));
    const line = p.getByTestId('captures-unavailable');
    assert((await line.innerText()).trim() === UNAVAILABLE, 'the line says: ' + (await line.innerText()));
    assert((await line.locator('button').count()) === 0, 'the line can be dismissed');
    const h = (await p.locator('section.content h1').first().innerText()).trim();
    assert(!/^nothing needs you/i.test(h), 'the headline is an all-clear: ' + h);
    assert(!/Nothing needs you right now\./.test(await body(p)), 'the screen says nothing needs you');
    await shot(p, 'c3-unavailable-line');
    return h;
  });

  await check('C4 the notes are readable again and the person retries with the words still in the box: it is saved, the line goes, and the page is never reloaded', async () => {
    restore(); restore = null;
    const draft = await box().inputValue();
    assert(draft === 'Remind me to send the invoice to Maria tomorrow', 'the draft is not in the box to retry: "' + draft + '"');
    const t0 = Date.now();
    await p.getByRole('button', { name: 'Capture' }).click();
    const ok = await until(async () => /Reminder set for|You already captured this/.test(await body(p)) && (await p.getByTestId('captures-unavailable').count()) === 0 && (await p.getByTestId('capture-unavailable').count()) === 0, 20000);
    lags.push({ label: 'C4 retry saves', seconds: Math.round((Date.now() - t0) / 100) / 10, within_bound: ok });
    assert(ok, 'the retry was not saved, or the line stayed: ' + (await body(p)).slice(0, 400));
    assert(loads === drawnLoads, 'the page was loaded again');
    assert((await box().inputValue()) === '', 'the box still holds the words after they were saved');
    const saved = (await api('GET', '/api/projects/main/capture')).json;
    assert(saved.some((c) => /invoice to Maria/i.test(c.content)), 'the retried note is not in the saved list');
    assert(/call John/i.test(await body(p)), 'the earlier due reminder is gone');
    await shot(p, 'c4-recovered');
    return `${lags[lags.length - 1].seconds} s`;
  });
  await check('C5 what the person retried is in the file, not only in the memory of the running app', async () => {
    const db = new DatabaseSync(find('capture.db'));
    try { db.exec('PRAGMA wal_checkpoint(FULL)'); } catch { }
    const rows = db.prepare('SELECT doc FROM captures').all().map((r) => JSON.parse(r.doc).content);
    db.close();
    assert(rows.some((c) => /invoice to Maria/i.test(c)), 'the note is not in capture.db (' + rows.length + ' rows: ' + rows.join(' | ').slice(0, 200) + '): it would be lost at the next restart');
    return rows.length + ' notes in the file';
  });
  // C1b: the intake takes a long time to build after a start (injected: source runs only). A second window's read meanwhile is answered "loading": it is no all-clear, it says so
  // in the app's own words, and the reminders appear by themselves when the build is done, with no reload.
  {
    const words = sideArg.split(' '); const at = words.findIndex((w) => /sidecar_main\.py$/.test(w));
    if (fs.existsSync(sideArg) || at < 0) { results.push({ name: 'C1b the intake is slow to build: "loading" is no all-clear and the reminders appear without a reload', status: 'UNSUPPORTED', detail: 'an installed sidecar cannot be given a slow disk from here; the unit tests and the source run cover it' }); console.log('UNSUPPORTED  C1b'); }
    else await check('C1b the intake is slow to build: a second window is told "loading" (no items, no all-clear, the app\'s sentence, no dismiss), and the reminders appear by themselves with no reload', async () => {
      await ctx.close(); await stopService();
      const slow = [...words.slice(0, at), path.join(HERE, 'fault_injection_main.py'), '--fault=slow-intake:' + (process.env.AA_SLOW_INTAKE_S || '25')].join(' ');
      const url2 = await startService(slow);
      const ctxA = await browser.newContext({ viewport: { width: 1280, height: 900 } }); const pa = await ctxA.newPage();
      let asked = false; pa.on('request', (r) => { if (/\/api\/projects\/[^/]+\/today$/.test(new URL(r.url()).pathname)) asked = true; });
      await pa.goto(url2);                                                    // this window's first read starts the slow build
      assert(await until(async () => asked && !!(await pa.evaluate(() => sessionStorage.getItem('agentic_os.session'))), 30000), 'the first window never asked for Today');
      const token = await pa.evaluate(() => sessionStorage.getItem('agentic_os.session'));
      ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
      await ctx.addInitScript((t) => { try { sessionStorage.setItem('agentic_os.session', t); } catch { } }, token);
      p = await ctx.newPage(); firstFeeds = []; loads = 0; label = 'B (while the first is still building)';
      p.on('pageerror', (e) => pageErrors.push(String(e).slice(0, 200))); p.on('load', () => { loads += 1; });
      p.on('response', async (r) => { if (/\/api\/projects\/[^/]+\/today$/.test(new URL(r.url()).pathname)) { try { const j = await r.json(); firstFeeds.push(j); if (firstFeeds.length === 1) firstAnswers.push({ window: label, state: (j.captures || {}).state ?? '(none)', items: (j.items || []).length, headline: j.headline }); } catch { } } });
      await p.goto(new URL(url2).origin + '/');
      assert(await until(async () => firstFeeds.length > 0 && (await p.locator('section.content h1').count()) > 0, 30000), 'the second window never drew Today: ' + (await body(p)).slice(0, 300));
      drawnLoads = loads;
      const first = firstFeeds[0];
      assert((first.captures || {}).state === 'loading', 'the second window\'s first answer was not "loading" (captures.state "' + (first.captures || {}).state + '", ' + first.items.length + ' items): the injected delay was not longer than the app\'s own wait');
      assert(first.items.length === 0, 'a "loading" answer lists items');
      const line = p.getByTestId('captures-loading');
      assert(await until(async () => (await line.count()) === 1, 10000), 'no line says the notes are being read: ' + (await body(p)).slice(0, 300));
      assert((await line.innerText()).trim() === first.captures.cannot_tell && (await line.locator('button').count()) === 0, 'the line is not the app\'s sentence, or it can be dismissed: ' + (await line.innerText()));
      const h = (await p.locator('section.content h1').first().innerText()).trim();
      assert(!/nothing needs you/i.test(h) && !/Nothing needs you right now/.test(await body(p)), 'an all-clear while loading: ' + h);
      await shot(p, 'c1b-loading');
      const t0 = Date.now();
      assert(await until(async () => /call John/i.test(await body(p)) && (await p.getByTestId('captures-loading').count()) === 0, 60000, 200), 'the reminder did not appear by itself: ' + (await body(p)).slice(0, 400));
      lags.push({ label: 'C1b reminder appears after the build', seconds: Math.round((Date.now() - t0) / 100) / 10, within_bound: true });
      assert(loads === drawnLoads, 'the page was loaded again');
      const done = (await p.locator('section.content h1').first().innerText()).trim();
      assert(/\b1 thing needs your decision/i.test(done), 'the headline after the build says: ' + done);
      await ctxA.close();
      return `loading (${first.items.length} items) → "${done}" ${lags[lags.length - 1].seconds} s after the first window's build ended`;
    });
  }
  await check('no uncaught page error', async () => { assert(pageErrors.length === 0, pageErrors.join('; ')); return 'none'; });
} catch (e) { results.push({ name: 'the run stopped', status: 'FAIL', detail: (String(e && e.stack || e).slice(0, 600) + '\n--- page: ' + (p ? (await body(p)).slice(0, 300) : '') + '\n--- service log tail: ' + log.replace(/#lc=\S+/g, '#lc=…').slice(-500)).slice(0, 1800) }); }
try { if (restore) restore(); } catch { }
await browser.close().catch(() => { });
await stopService().catch(() => { });
const failed = results.filter((r) => r.status !== 'PASS' && r.status !== 'UNSUPPORTED');
const out = { passed: results.filter((r) => r.status === 'PASS').length, failed: failed.length, unsupported: results.filter((r) => r.status === 'UNSUPPORTED').length, browser: BROWSER, ui, first_answers: firstAnswers, results, lags };
if (outFile) fs.writeFileSync(outFile, JSON.stringify(out, null, 1));
if (evDir) fs.writeFileSync(path.join(evDir, 'capture_evidence.json'), JSON.stringify(out, null, 1));
console.log(`${out.passed} passed, ${out.failed} failed (${BROWSER}${ui.override ? ', UI OVERRIDE: not the pinned bundle' : ''})`);
process.exit(failed.length ? 1 : 0);
