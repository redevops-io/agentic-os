// What a person sees when something is not known or not answering, in a real browser against real sidecars.
//
//  A. HEALTH. Sidecars with: no deployment named; one that cannot be reached; a local stand-in that answers slowly with a finding; one
//     that never answers; one that answers cleanly. The top bar is read every 250 ms from the first paint until it settles: at every
//     reading it is one of four explicit states (not checked, checking, unavailable, checked with a result), never a bare "…", and green
//     only for "checked, OK". "Checking" ends within a stated time. The Deployment health screen reaches an explicit state in bounded time,
//     says nothing is simulated, and does not call a deployment nobody named "unreachable".
//  B. LOADING HAS AN END. Every screen is opened while its reads hang for ever, and again while they fail: within the stated time it
//     says what could not be loaded and what to do, offers a retry, prints no raw error, and recovers by itself once the reads work.
//     (A "?hang?" here is the browser holding the request; the app itself is healthy.)
//
//   node failure_states_ui.mjs <path to redevops-sidecar> <result.json> [<evidence directory>]
//   needs: playwright in $PW_ROOT. AA_BROWSER=chromium|webkit. AA_UI_DIR serves another UI build (the result says so).
// Throwaway profiles only. Every wait is on a condition with a stated limit; no check passes because time went by.
import { createRequire } from 'node:module';
import { spawn } from 'node:child_process';
import http from 'node:http';
import os from 'node:os'; import fs from 'node:fs'; import path from 'node:path';
const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
let pw; try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
const [side, outFile, evDir] = process.argv.slice(2);
const BROWSER = process.env.AA_BROWSER || 'chromium';
const LOAD_LIMIT_S = 20;             // a read gives up after 15 s, body included; the rest is for drawing it
const RECOVER_LIMIT_S = 40;          // a failed screen reads again by itself (10 s in the installed app; 30 s where there is no store)
const CHECKING_LIMIT_S = 30;         // "checking" must have ended: the app stops saying it after 20 s, and one inspection is bounded at 12 s
const results = []; const timings = [];
if (evDir) fs.mkdirSync(evDir, { recursive: true });
const record = (name, ok, detail) => { results.push({ name, status: ok ? 'PASS' : 'FAIL', detail: String(detail ?? '').slice(0, 700) }); console.log((ok ? 'PASS  ' : 'FAIL  ') + name + (ok ? '' : '  | ' + String(detail).slice(0, 400))); };
const check = async (name, fn) => { try { record(name, true, await fn()); } catch (e) { record(name, false, e && e.message || e); } };
const assert = (c, m) => { if (!c) throw new Error(m); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const flat = (t) => String(t || '').replace(/\s+/g, ' ').trim();

// a stand-in deployment: its four read endpoints, with a delay before each answer
const READS = (finding) => ({ '/health': { status: 'ok', core: 'stub-core', connected: true }, '/api/activity': { connected: true, has_threat: false, kpis: [], decisions: [] },
  '/api/backups/status': { total: 1, ok: finding ? 0 : 1, never: finding ? ['iso-stub-store'] : [], no_offsite: [], unencrypted: [] }, '/api/network/review': { peers: 1, connected: 1, risks: [] } });
const stub = async (delayMs, finding) => {
  const bodies = READS(finding);
  const server = http.createServer((q, r) => { setTimeout(() => { const b = bodies[q.url]; r.writeHead(b ? 200 : 404, { 'content-type': 'application/json' }); r.end(JSON.stringify(b || {})); }, delayMs); });
  await new Promise((ok) => server.listen(0, '127.0.0.1', ok));
  return { url: `http://127.0.0.1:${server.address().port}`, close: () => { server.closeAllConnections?.(); server.close(); } };
};

// an installed sidecar is one file; a source checkout is a command ("python path/sidecar_main.py"), which needs no wrapper script on any system
const launchOf = (side, args) => { const words = fs.existsSync(side) ? [side] : side.split(' '); return [words[0], [...words.slice(1), ...args]]; };
let nextPort = 29300 + Math.floor(Math.random() * 90);
const startSidecar = async (extra) => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'aa-fail-'));
  const env = { PATH: process.env.PATH, HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'Local'), APPDATA: path.join(home, 'AppData'), XDG_STATE_HOME: path.join(home, 'state'),
    XDG_DATA_HOME: path.join(home, 'share'), TMPDIR: process.env.TMPDIR || os.tmpdir(), TEMP: process.env.TEMP || os.tmpdir(), TMP: process.env.TMP || os.tmpdir(),
    SYSTEMROOT: process.env.SYSTEMROOT || '', LANG: 'C.UTF-8', PROJECTS_PORT: String(nextPort++), ...extra };
  if (process.env.PYTHONPATH) env.PYTHONPATH = process.env.PYTHONPATH;
  if (process.env.AA_UI_DIR) env.PROJECTS_UI_DIR = path.resolve(process.env.AA_UI_DIR);
  const proc = spawn(...launchOf(side, ['serve', '--exit-on-stdin-eof']), { env, stdio: ['pipe', 'pipe', 'pipe'] });
  let log = ''; proc.stdout.on('data', (d) => log += d); proc.stderr.on('data', (d) => log += d);
  let url; for (let i = 0; i < 240 && !url && proc.exitCode === null; i++) { await sleep(500); url = (log.match(/https?:\/\/127\.0\.0\.1:\d+\/#lc=[A-Za-z0-9_-]+/) || [])[0]; }
  assert(url, 'the sidecar did not print its launch link: ' + log.slice(-500).replace(/#lc=\S+/g, '#lc=…'));
  return { url, origin: new URL(url).origin, stop: async () => { try { proc.stdin.end(); } catch { } await sleep(700); try { proc.kill(); } catch { } try { fs.rmSync(home, { recursive: true, force: true }); } catch { } } };   // only this process, by its handle
};
const browser = await pw[BROWSER].launch();
const shot = async (p, label) => { if (evDir) await p.screenshot({ path: path.join(evDir, label.replace(/[^a-z0-9]+/gi, '-').toLowerCase() + '.png') }).catch(() => { }); };

const PRETEND = /simulat|\bfake|\bmock|never mutated|illustrative/i;
const LABELS = /^Health: (not checked|checking…|unavailable|checked, OK|checked, needs attention|checked, failing)$/;
const healthCase = async (name, extra, finalLabel, { passesThroughChecking = false, inspection }) => {
  const sc = await startSidecar(extra);
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } }); const p = await ctx.newPage();
  try {
    const t0 = Date.now();
    await p.goto(sc.url);
    // every reading of the top bar from the first paint: whatever carries the health there
    const readings = []; let settledAt = null, sawChecking = false;
    const pill = () => p.evaluate(() => { const h = document.querySelector('.topbar'); if (!h) return null; const el = h.querySelector('.healthpill') || [...h.querySelectorAll('.pill')].at(-1); if (!el) return null;
      const pillEl = el.classList.contains('pill') ? el : el.querySelector('.pill'); return { text: el.innerText.replace(/\s+/g, ' ').trim(), green: !!pillEl && pillEl.classList.contains('ok'), title: el.getAttribute('title') || '' }; });
    while (Date.now() - t0 < CHECKING_LIMIT_S * 1000) {
      const r = await pill();
      if (r) { if (!readings.length || readings.at(-1).text !== r.text || readings.at(-1).green !== r.green) readings.push(r); if (r.text === 'Health: checking…') sawChecking = true;
        if (r.text === finalLabel) { settledAt = settledAt ?? Date.now(); if (Date.now() - settledAt > 2500) break; } else settledAt = null; }
      await sleep(250);
    }
    const seen = readings.map((r) => r.text + (r.green ? ' [green]' : '')).join(' -> ');
    await check(`health (${name}) :: every reading is an explicit state`, async () => { const bad = readings.filter((r) => !LABELS.test(r.text)); assert(readings.length && !bad.length, 'the top bar said: ' + seen); return seen; });
    await check(`health (${name}) :: green only for "checked, OK"`, async () => { const bad = readings.filter((r) => r.green && r.text !== 'Health: checked, OK'); assert(!bad.length, seen); return seen; });
    await check(`health (${name}) :: settles on "${finalLabel}" within ${CHECKING_LIMIT_S} s`, async () => { assert(settledAt, 'the top bar said: ' + (seen || '(nothing)')); const took = Math.round((settledAt - t0) / 100) / 10; timings.push({ what: 'health ' + name, seconds: took }); return took + ' s'; });
    if (passesThroughChecking) await check(`health (${name}) :: says "checking" while the check runs`, async () => { assert(sawChecking, seen); return seen; });
    // the Deployment health screen, opened fresh
    await p.evaluate(() => { window.location.hash = '#/inspection'; });
    const t1 = Date.now(); let all = '', state = '';
    while (Date.now() - t1 < LOAD_LIMIT_S * 1000) {
      all = flat(await p.locator('section.content').first().innerText().catch(() => ''));
      state = await p.evaluate(() => document.querySelector('section.content [data-health-state]')?.textContent?.trim() || '');
      if (all && !/^(inspecting live deployment|checking the deployment|loading)/i.test(all)) break;
      await sleep(250);
    }
    await check(`health (${name}) :: Deployment health reaches an explicit state within ${LOAD_LIMIT_S} s`, async () => {
      assert(!/^(inspecting live deployment|checking the deployment|loading)/i.test(all), 'still: ' + all.slice(0, 160)); assert(inspection.test(state || all), `expected ${inspection}, shows state '${state}': ${all.slice(0, 220)}`); return state || all.slice(0, 120); });
    await check(`health (${name}) :: nothing on a real installation says simulated, fake or mock`, async () => { const m = (await flat(await p.locator('body').innerText())).match(PRETEND); assert(!m, 'it says: ' + all.slice(Math.max(0, all.search(PRETEND) - 80), all.search(PRETEND) + 120)); return 'none'; });
    // "No deployment is connected, so nothing is checked here" (Projects UI v0.5.13) says the opposite of a claim, and is not read as one
    if (name === 'no deployment named') await check('health (no deployment named) :: a deployment nobody named is not called unreachable, and no result is claimed', async () => { assert(!/unreachable|posture is clean|connected/i.test(all.replace(/not connected|no deployment is connected/gi, '')), all.slice(0, 240)); return 'ok'; });
    await shot(p, 'health ' + name);
  } finally { await ctx.close(); await sc.stop(); }
};

const SCREENS = ['today', 'approvals', 'applications', 'context', 'missions', 'dashboards', 'overview', 'attention', 'social', 'discovery', 'activity', 'workflows', 'apps', 'agents', 'sources', 'inspection', 'settings', 'sidekick'];
const NOTHING_TO_LOAD = new Set(['settings', 'sidekick']);        // their first tab shows no data of the app's
const RAW = /RAW-TRANSPORT-TEXT|unexpected token|syntaxerror|failed to fetch|load failed|aborterror|internal server error/i;
const NOTHING = /nothing needs (you|a person)|no items need you|nothing is waiting\.|no application yet|no agent is connected|no folder is remembered|no events for|no missions in this state/i;
const COULD_NOT = /couldn.t load|could not|cannot (tell|show)|isn.t responding|took too long|didn.t accept|out of date|doesn.t provide|did not answer/i;
const loadingSweep = async () => {
  const sc = await startSidecar({});
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  try {
    const first = await ctx.newPage(); await first.goto(sc.url);
    await first.waitForFunction(() => Object.keys(window.sessionStorage).length > 0, null, { timeout: 60000 });
    const items = await first.evaluate(() => Object.entries({ ...window.sessionStorage }));
    const held = (u) => u.pathname.startsWith('/api/') && !u.pathname.startsWith('/api/local/') && u.pathname !== '/api/desktop';
    for (const [mode, handler] of [['reads that never answer', () => new Promise(() => { })], ['reads that fail', (r) => r.fulfill({ status: 500, contentType: 'application/json', body: '{"detail":"RAW-TRANSPORT-TEXT"}' })]]) {
      for (let i = 0; i < SCREENS.length; i += 6) {
        await Promise.all(SCREENS.slice(i, i + 6).map(async (name) => {
          const p = await ctx.newPage();
          await p.addInitScript((it) => { for (const [k, v] of it) if (!window.sessionStorage.getItem(k)) window.sessionStorage.setItem(k, v); }, items);
          await p.route(held, handler);
          const t0 = Date.now(); await p.goto(sc.origin + '/#/' + name);
          const needs = !NOTHING_TO_LOAD.has(name); let bad = ['not read'], all = '';
          while (bad.length && Date.now() - t0 < LOAD_LIMIT_S * 1000) {
            all = flat(await p.locator('section.content').first().innerText().catch(() => ''));
            bad = [];
            if (!all || /^(today\s*)?(loading|checking the deployment|inspecting live)/i.test(all) || /\bLoading (dashboards|social)/i.test(all)) bad.push('still loading: ' + all.slice(0, 120));
            else {
              if (RAW.test(all)) bad.push('prints the raw error: ' + all.slice(0, 200));
              if (NOTHING.test(all)) bad.push('says "nothing" about what it could not read: ' + all.match(NOTHING)[0]);
              if (needs && !COULD_NOT.test(all)) bad.push('does not say it could not be loaded: ' + all.slice(0, 200));
              if (needs && !(await p.locator('section.content').getByRole('button', { name: 'Try again', exact: true }).count())) bad.push('offers no retry');
            }
            if (bad.length) await sleep(500);
          }
          const took = Math.round((Date.now() - t0) / 100) / 10;
          record(`${mode} :: ${name} reaches an explicit state with a retry within ${LOAD_LIMIT_S} s`, !bad.length, bad.length ? bad.join(' · ') : took + ' s');
          if (!bad.length) timings.push({ what: `${mode}: ${name}`, seconds: took }); else await shot(p, `${mode} ${name}`);
          await p.unrouteAll({ behavior: 'ignoreErrors' });
          const t1 = Date.now(); let left = ['not read'];
          while (left.length && Date.now() - t1 < RECOVER_LIMIT_S * 1000) {
            all = flat(await p.locator('section.content').first().innerText().catch(() => ''));
            left = !all || /^(today\s*)?(loading|checking the deployment)/i.test(all) || (needs && /couldn.t load|isn.t responding|could not be loaded|I cannot (tell|confirm)/i.test(all)) || RAW.test(all) ? ['still: ' + all.slice(0, 160)] : [];
            if (left.length) await sleep(500);
          }
          record(`${mode} :: ${name} recovers by itself once the reads work`, !left.length, left.join(' · ') || `${Math.round((Date.now() - t1) / 100) / 10} s`);
          await p.close();
        }));
      }
    }
  } finally { await ctx.close(); await sc.stop(); }
};

let ui = { override: !!process.env.AA_UI_DIR };
try {
  await healthCase('no deployment named', {}, 'Health: not checked', { inspection: /^Not checked$|not checked/i });
  await healthCase('named, cannot be reached', { PROJECTS_INSPECTION_TARGET: 'http://127.0.0.1:9' }, 'Health: unavailable', { inspection: /unavailable/i });
  for (const [name, delay, finding, label, opts] of [
    ['answers slowly, with a finding', 2000, true, 'Health: checked, needs attention', { passesThroughChecking: true, inspection: /^Checked: 1 finding/i }],
    ['never answers', 600000, true, 'Health: unavailable', { passesThroughChecking: true, inspection: /unavailable/i }],
    ['answers, nothing found', 50, false, 'Health: checked, OK', { inspection: /^Checked: no findings/i }]]) {
    const s = await stub(delay, finding);
    try { await healthCase(name, { PROJECTS_INSPECTION_TARGET: s.url }, label, opts); } finally { s.close(); }
  }
  await loadingSweep();
} catch (e) { record('the run stopped', false, String(e && e.stack || e).replace(/#lc=\S+/g, '#lc=…')); }
finally { await browser.close().catch(() => { }); }
const failed = results.filter((r) => r.status !== 'PASS');
const out = { browser: BROWSER, limits_s: { load: LOAD_LIMIT_S, recover: RECOVER_LIMIT_S, checking: CHECKING_LIMIT_S }, ui, passed: results.length - failed.length, failed: failed.length, results, timings };
if (outFile) fs.writeFileSync(outFile, JSON.stringify(out, null, 1));
console.log(`${out.passed} passed, ${out.failed} failed (${BROWSER}${ui.override ? ', UI OVERRIDE: not the pinned bundle' : ''})`);
process.exit(failed.length ? 1 : 0);
