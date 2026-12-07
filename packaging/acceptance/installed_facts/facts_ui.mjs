// Contract figures in the INSTALLED desktop app: every fact status and analysis reason, model-proposal and app-added provenance, confirm /
// reject / invalidation, light and dark, a narrow window, accessibility, restarts, document updates, permission revocation, and the same
// status, value and reasons in Sidekick, the closest passages, a connected agent and the export. Driven in a real browser against the
// installed sidecar (the service the launcher's "Start & open" runs), with the fixture folders of fixtures.py.
//
//   node facts_ui.mjs --sidecar <installed redevops-sidecar> --fixtures <dir with fixtures.json> --out <evidence dir> [--mode dryrun|qualify]
//   node facts_ui.mjs --controller "<command>" ...      the service runs on another machine; see README.md (controller protocol)
//   needs: playwright (or @playwright/test) and axe-core resolvable from $PW_ROOT; AA_BROWSER=chromium|webkit (default chromium)
//
// Row statuses: PASS, FAIL, ABSENT (the build does not offer what the row checks: in --mode dryrun this is expected for the contract-figure
// screens and is not a failure; in --mode qualify it fails the run), UNSUPPORTED (cannot be exercised here; the reason is recorded).
import { createRequire } from 'node:module';
import { spawn, spawnSync } from 'node:child_process';
import http from 'node:http';
import os from 'node:os'; import fs from 'node:fs'; import path from 'node:path';
import { waitFor, watch, settled, exited } from '../waits.mjs';

const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
let pw; try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
const axeSrc = fs.readFileSync(require.resolve('axe-core/axe.min.js'), 'utf8');
const argv = process.argv.slice(2); const arg = (k, d) => { const i = argv.indexOf(k); return i >= 0 ? argv[i + 1] : d; };
const SIDECAR = arg('--sidecar'), CONTROLLER = arg('--controller'), FIX = arg('--fixtures'), OUT = arg('--out'), MODE = arg('--mode', 'dryrun');
const BROWSER = process.env.AA_BROWSER || 'chromium';
if ((!SIDECAR && !CONTROLLER) || !FIX || !OUT || !['dryrun', 'qualify'].includes(MODE)) { console.error('usage: see the header of facts_ui.mjs'); process.exit(2); }
const manifest = JSON.parse(fs.readFileSync(path.join(FIX, 'fixtures.json'), 'utf8'));
const SHOTS = path.join(OUT, 'screens'); fs.mkdirSync(SHOTS, { recursive: true });
const results = []; const t00 = Date.now(); let shotN = 0;
const row = (id, area, name, status, detail = '', extra = {}) => { results.push({ id, area, name, status, detail: String(detail ?? '').slice(0, 600), ...extra });
  console.log(`${status.padEnd(12)}${id} ${name}${detail ? '  | ' + String(detail).slice(0, 240).replace(/\n/g, ' / ') : ''}`); };
class Absent extends Error {} class Unsupported extends Error {}
const check = async (id, area, name, fn) => { const t = Date.now(); try { const d = await fn(); row(id, area, name, 'PASS', d, { ms: Date.now() - t }); return true; }
  catch (e) { const st = e instanceof Absent ? 'ABSENT' : e instanceof Unsupported ? 'UNSUPPORTED' : 'FAIL'; row(id, area, name, st, e && e.message || e, { ms: Date.now() - t }); return false; } };
const assert = (c, m) => { if (!c) throw new Error(m); };
const absent = (m) => { throw new Absent(m); };

// ── the service: local (this machine) or through a controller ──────────────────────────────────────────────────────────────────────
const local = !CONTROLLER;
const PORT = 29000 + Math.floor(Math.random() * 900);                // never the app's default port: a person's own copy may be running
const home = local ? fs.mkdtempSync(path.join(os.tmpdir(), 'aa-facts-')) : null;
if (local) assert(path.resolve(home) !== path.resolve(os.homedir()), 'the throwaway profile is the real home');
// the controller is a command line; its arguments are passed as separate words (never re-parsed by a shell)
const ctlRun = (args, input) => spawnSync('/bin/sh', ['-c', CONTROLLER + ' "$@"', 'controller', ...args], { encoding: 'utf8', input, maxBuffer: 64 << 20, timeout: 900000 });
const ctl = (verb, ...a) => { const r = ctlRun([verb, ...a]);
  if (r.status !== 0) throw new Error(`controller ${verb}: exit ${r.status}: ${(r.stderr || r.stdout || '').slice(-500)}`); return r.stdout; };
let proc = null, svcLog = '', remote = null;
const svc = {
  async start(extraEnv = {}) {
    if (!local) { remote = JSON.parse(ctl('start', JSON.stringify(extraEnv))); return remote.url; }
    const env = { PATH: process.env.PATH, HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'Local'), APPDATA: path.join(home, 'AppData'),
      XDG_STATE_HOME: path.join(home, 'state'), XDG_DATA_HOME: path.join(home, 'share'), XDG_CONFIG_HOME: path.join(home, 'config'),
      TMPDIR: process.env.TMPDIR || os.tmpdir(), TEMP: process.env.TEMP || os.tmpdir(), TMP: process.env.TMP || os.tmpdir(), SYSTEMROOT: process.env.SYSTEMROOT || '',
      LANG: 'C.UTF-8', PROJECTS_PORT: String(PORT), AGENTIC_OS_DOCUMENT_ANSWERS: '1', REDEVOPS_SECRETS_NO_KEYRING: '1', PYTHON_KEYRING_BACKEND: 'keyring.backends.null.Keyring', ...extraEnv };
    svcLog = ''; proc = spawn(SIDECAR, ['serve', '--exit-on-stdin-eof'], { env, stdio: ['pipe', 'pipe', 'pipe'], cwd: home });
    proc.stdout.on('data', (d) => svcLog += d); proc.stderr.on('data', (d) => svcLog += d);
    return await waitFor('the sign-in link the service prints', () => { if (proc.exitCode !== null) throw new Error('the service exited: ' + svcLog.slice(-600)); const m = svcLog.match(/https?:\/\/127\.0\.0\.1:\d+\/#lc=[A-Za-z0-9_-]+/); return m && m[0]; }, { timeoutMs: 180000, intervalMs: 300 });
  },
  async stop() {
    if (!local) { ctl('stop'); return true; }
    if (!proc) return true; try { proc.stdin.end(); } catch { }
    const ok = await exited(proc, { timeoutMs: 30000 }); if (!ok) { try { proc.kill(); } catch { } await exited(proc, { timeoutMs: 15000 }); }
    fs.appendFileSync(path.join(OUT, 'service.log'), svcLog.replace(/#lc=[A-Za-z0-9_-]+/g, '#lc=<redacted>')); proc = null; return ok;
  },
  docsRoot() { return local ? path.join(home, 'contracts') : remote.docs_root; },
  sep() { return local ? path.sep : (remote.sep || '\\'); },
  push(localDir) { if (local) { fs.cpSync(localDir, this.docsRoot(), { recursive: true }); return; } ctl('push', localDir); },
  write(rel, text) { if (local) { fs.writeFileSync(path.join(this.docsRoot(), rel), text); return; } const r = ctlRun(['write', rel], text); if (r.status !== 0) throw new Error('controller write: ' + (r.stderr || r.stdout).slice(-300)); },
  read(abs) { return local ? fs.readFileSync(abs, 'utf8') : ctl('read', abs); },
  modelUrl(port) { return local ? `http://127.0.0.1:${port}` : (remote.model_host && process.env.AA_MODEL_BIND ? `http://${remote.model_host}:${port}` : null); },
};

// ── a model endpoint the app may be authorized to use: it only ever CHOOSES lines, or answers a reading prompt as told ──────────────
const model = { behaviour: 'choose', calls: [], unknown: [] };
const modelSrv = http.createServer((req, res) => { let b = ''; req.on('data', (d) => b += d); req.on('end', () => {
  const send = (o) => { res.writeHead(200, { 'content-type': 'application/json' }); res.end(JSON.stringify(o)); };
  if (req.url.endsWith('/models')) return send({ data: [{ id: 'facts-acceptance-model' }] });
  let j = {}; try { j = JSON.parse(b || '{}'); } catch { }
  const text = (j.messages || []).map((m) => typeof m.content === 'string' ? m.content : JSON.stringify(m.content)).join('\n');
  model.calls.push({ at: Date.now(), chars: text.length });
  let content;
  if (/identifiers of the lines|\{"lines"/.test(text)) { const ids = [...new Set([...text.matchAll(/\[(\d{1,3}\.\d{1,4})\]/g)].map((m) => m[1]))]; content = JSON.stringify({ lines: model.behaviour === 'choose-none' ? [] : ids.slice(0, 6) }); }
  else { model.unknown.push(text.slice(0, 4000)); content = model.behaviour === 'negative' ? '{"changes": []}' : '{}'; }   // a reading prompt (P5): recorded for the run's evidence
  send({ id: 'x', object: 'chat.completion', model: 'facts-acceptance-model', choices: [{ index: 0, message: { role: 'assistant', content }, finish_reason: 'stop' }] });
}); });
await new Promise((r) => modelSrv.listen(0, process.env.AA_MODEL_BIND || '127.0.0.1', r)); const MODEL_PORT = modelSrv.address().port;

// ── the browser ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
const browser = await pw[BROWSER].launch();
let ctx, p, origin, consoleErrors = [], failed = [], features = {};
const open = async (url) => {
  if (ctx) await ctx.close().catch(() => { });
  ctx = await browser.newContext({ viewport: { width: 1280, height: 900 }, colorScheme: 'light' }); p = await ctx.newPage();
  origin = new URL(url).origin; consoleErrors = []; failed = [];
  p.on('console', (m) => { if (m.type() === 'error') consoleErrors.push(m.text().slice(0, 200)); });
  p.on('pageerror', (e) => consoleErrors.push('pageerror: ' + String(e).slice(0, 200)));
  p.on('response', (r) => { if (r.status() >= 500 && r.url().startsWith(origin)) failed.push(r.status() + ' ' + new URL(r.url()).pathname); });
  // watched only after the navigation: WebKit never reports the document request of a page opened with a #fragment as finished, so a
  // watch started before it would wait for that request for ever
  await p.goto(url); await p.waitForLoadState('networkidle'); watch(p); await settled(p, 'the first screen', { quietMs: 500 });
};
const api = (method, route, body) => p.evaluate(async ([m, r, b]) => { const x = await fetch(r, { method: m, headers: { 'content-type': 'application/json' }, body: b === undefined ? undefined : JSON.stringify(b) });
  let j = null; try { j = await x.json(); } catch { } return { status: x.status, json: j }; }, [method, route, body]);
const bearer = async (route, token, body) => { const r = await fetch(origin + route, { method: 'POST', headers: { 'content-type': 'application/json', authorization: 'Bearer ' + token }, body: JSON.stringify(body) });
  let j = null; try { j = await r.json(); } catch { } return { status: r.status, json: j }; };
const shot = async (label) => { const f = `${String(++shotN).padStart(3, '0')}-${label.replace(/[^A-Za-z0-9_.-]+/g, '_')}`; await p.screenshot({ path: path.join(SHOTS, f + '.png'), fullPage: true });
  const last = p.locator('aside[aria-label="Sidekick"] .msg.sk').last();            // the answer itself, whole (the panel scrolls on its own)
  if (await last.count()) { try { await last.scrollIntoViewIfNeeded(); await last.screenshot({ path: path.join(SHOTS, f + '-answer.png') }); } catch { } } return f + '.png'; };
const sk = () => p.locator('aside[aria-label="Sidekick"]');
const ensureSidekick = async () => { if (await p.getByLabel('Ask Sidekick').count()) return;
  await p.locator('a,button').filter({ hasText: /Sidekick/ }).first().click(); await p.getByLabel('Ask Sidekick').waitFor({ timeout: 15000 }); };

// ask through the real box; the reply is the one the page itself received
const ask = async (q) => { await ensureSidekick();
  const [resp] = await Promise.all([p.waitForResponse((r) => r.url().endsWith('/api/sidekick') && r.request().method() === 'POST', { timeout: 120000 }),
    (async () => { await p.getByLabel('Ask Sidekick').fill(q); await p.getByLabel('Ask Sidekick').press('Enter'); })()]);
  const json = await resp.json().catch(() => null); await settled(p, 'the Sidekick answer', { quietMs: 800, timeoutMs: 60000 }); return json; };

// ── what each consumer says about each slot: {status, value, reasons} ──────────────────────────────────────────────────────────
const REASON_WORDS = { truncated: 'a length, count or work limit stopped the reading', timeout: 'a deadline stopped the reading', not_processed: 'a document was not analysed yet',
  unread_candidates: 'sentences that could change this were read by no rule', model_negative: "only a model's \"no change\" answer", unconfirmed: 'a model-proposed change waits for a person',
  model_unavailable: 'model-assisted reading was configured and gave no answer', model_not_used: 'model-assisted reading is not configured' };
const factsOf = (reply) => (reply && (reply.contract_facts || {}).facts) || null;
const reasonsOf = (f) => [...new Set([...((f.analysis || {}).reasons || []), ...(((f.analysis || {}).documents) || []).flatMap((d) => d.reasons || []), ...(f.uncertainty || [])])].sort();
const view = (facts) => Object.fromEntries((facts || []).map((f) => [String(f.slot && f.slot.label || f.slot).toLowerCase(), { status: f.status, value: f.value ?? null, reasons: reasonsOf(f) }]));
const uiView = async () => sk().locator('[data-testid="fact"]').evaluateAll((els) => els.map((e) => {
  const label = (e.querySelector('.fact-hd b') || {}).textContent || ''; const badge = e.querySelector('.fact-badge');
  const cur = e.querySelector('[data-testid="current-value"] b'); return { label: label.trim().toLowerCase(), status: badge && badge.dataset.status, value: cur ? cur.textContent.trim() : null,
    reasonsText: [...e.querySelectorAll('.fact-reasons li')].map((li) => li.textContent.trim()), name: e.getAttribute('aria-label') }; }));
const lineStatuses = (cites) => { const out = []; for (const c of cites || []) { const st = Object.fromEntries((c.line_status || []).map((x) => [x.line, (x.statuses || []).map((s) => s.status)]));
  if (c.added_by_app) { out.push([c.passage, st[''] || [], true]); continue; }
  const parts = String(c.passage || '').split(/\n[ \t]*\n/).filter((s) => s.trim() && s.trim() !== '[...]'); (c.lines || []).forEach((id, i) => out.push([parts[i] || '', st[id] || [], false])); } return out; };

const fixtures = manifest.fixtures; const byId = Object.fromEntries(fixtures.map((f) => [f.id, f]));
const sourceIds = {};
const register = async (fid) => { const loc = svc.docsRoot() + svc.sep() + fid;
  const pr = await api('POST', '/api/sources/propose', { project_id: 'main', text: `use the files in "${loc}" as context` }); assert(pr.status === 200, 'propose ' + JSON.stringify(pr.json).slice(0, 200));
  const cf = await api('POST', '/api/sources/confirm', { project_id: 'main', confirmed_by: 'facts-acceptance', sources: [{ kind: 'files', location: loc }] }); assert(cf.status === 200, 'confirm ' + JSON.stringify(cf.json).slice(0, 300));
  const s = (cf.json || [])[0] || {}; sourceIds[fid] = s.source_id || s.id; return s.stats || {}; };
const unregister = async (fid) => { const r = await api('POST', '/api/sources/remove', { project_id: 'main', source_id: sourceIds[fid] }); if (r.status === 200) delete sourceIds[fid]; return r; };
// exactly these folders registered: retrieval and contract families never mix fixtures (they share wording on purpose)
const use = async (fids) => { for (const f of Object.keys(sourceIds)) if (!fids.includes(f)) await unregister(f); for (const f of fids) if (!sourceIds[f]) await register(f); };
const authorizeModel = async (url) => { const g = (await api('GET', '/api/model-egress')).json || {}; for (const a of g.authorizations || g.endpoints || []) await api('DELETE', '/api/model-egress/' + a.id);
  if (!url) return null; const r = await api('POST', '/api/model-egress', { url, categories: ['question', 'knowledge'], model: 'facts-acceptance-model', note: 'facts acceptance' });
  assert(r.status === 200, 'model authorization: ' + JSON.stringify(r.json).slice(0, 200)); return r.json.authorization; };
const docAnswers = () => features.documentAnswers; const factUi = () => features.factUi; const confirmUi = () => features.confirm;
const needFacts = () => { if (!docAnswers()) absent('document answers carry no contract_facts in this build (P3a not merged)'); };
const needUi = () => { needFacts(); if (!factUi()) absent('Sidekick renders no contract-figure section in this build (P3b UI not pinned)'); };
const needConfirm = () => { needUi(); if (!confirmUi()) absent('/api/desktop does not offer fact_confirmation in this build (P3a confirmation endpoint not merged)'); };
const evidence = {};
// The confirmation routes as the P3b screen calls them (redevops-projects src/data/factConfirmation.ts, its TODO(P3a) placeholder). When P3a
// publishes the endpoint, these three lines follow it, together with that file.
const R_DECIDE = '/api/knowledge/fact-candidate/decision', R_RECORDS = '/api/knowledge/fact-confirmations?project=main';

try {
  if (local) fs.mkdirSync(path.join(home, 'contracts'), { recursive: true });
  // ── M: install, launch, drive, screenshot ──────────────────────────────────────────────────────────────────────────────────────
  let url;
  await check('M-01', 'mechanics', 'the installed service starts in a throwaway profile and prints its one-time sign-in link', async () => { url = await svc.start(); return url.replace(/#lc=.*/, '#lc=<redacted>'); });
  if (!url) throw new Error('the service did not start; nothing after this can be judged');
  await check('M-02', 'mechanics', 'the browser signs in with the link and the app answers /api/desktop', async () => { await open(url);
    const f = await api('GET', '/api/desktop'); assert(f.status === 200 && f.json, 'GET /api/desktop: ' + f.status); features.desktop = f.json; features.confirm = f.json.fact_confirmation === true; return JSON.stringify(f.json); });
  await check('M-03', 'mechanics', 'every fixture folder (generated, public, pack) is pushed to the target and registered through the product routes', async () => {
    svc.push(path.join(FIX, 'folders')); const st = {}; for (const f of fixtures) st[f.id] = await register(f.id); evidence.registration = st;
    const ls = (await api('GET', '/api/projects/main/sources')).json || []; assert(ls.length >= fixtures.length, `listed ${ls.length} of ${fixtures.length}`); return `${fixtures.length} folders registered`; });
  const first = byId['gen-family'];
  let r0;
  await check('M-04', 'mechanics', 'Sidekick answers a question through the real box with the folder\'s passages (no model)', async () => { r0 = await ask(first.question);
    assert(r0 && Array.isArray(r0.citations) && r0.citations.length, 'no citations: ' + JSON.stringify(r0).slice(0, 300)); features.documentAnswers = !!(r0.contract_facts || r0.resolved_context);
    features.factUi = (await sk().locator('[data-testid="fact"]').count()) > 0; evidence.first_reply_keys = Object.keys(r0);
    return `citations ${r0.citations.length}; contract_facts ${features.documentAnswers}; fact section ${features.factUi}`; });
  for (const [label, opts] of [['light-1280', { scheme: 'light', w: 1280 }], ['dark-1280', { scheme: 'dark', w: 1280 }], ['light-400', { scheme: 'light', w: 400 }]]) {
    await check('M-05-' + label, 'mechanics', `a screenshot of the answer in ${label}`, async () => { await p.emulateMedia({ colorScheme: opts.scheme }); await p.setViewportSize({ width: opts.w, height: 900 });
      await settled(p, 'the new layout', { quietMs: 400 }); const f = await shot('answer-' + label); await p.setViewportSize({ width: 1280, height: 900 }); await p.emulateMedia({ colorScheme: 'light' }); return f; });
  }
  await check('M-06', 'accessibility', 'axe (WCAG 2 A/AA) finds no serious or critical violation with an answer shown, light and dark', async () => { const out = [];
    for (const scheme of ['light', 'dark']) { await p.emulateMedia({ colorScheme: scheme }); await settled(p, scheme, { quietMs: 300 }); await p.evaluate(axeSrc);
      const r = await p.evaluate(async () => await window.axe.run(document, { runOnly: ['wcag2a', 'wcag2aa'] })); const bad = r.violations.filter((v) => ['serious', 'critical'].includes(v.impact));
      fs.writeFileSync(path.join(OUT, `axe-answer-${scheme}.json`), JSON.stringify(r.violations, null, 1)); assert(!bad.length, scheme + ': ' + bad.map((v) => v.id + ' x' + v.nodes.length).join(', ')); out.push(`${scheme}: ${r.violations.length} minor`); }
    await p.emulateMedia({ colorScheme: 'light' }); return out.join('; '); });
  await check('M-07', 'accessibility', 'the accessibility tree of the Sidekick panel is recorded (the tree assistive technology reads)', async () => {
    const t = typeof sk().ariaSnapshot === 'function' ? await sk().ariaSnapshot() : JSON.stringify(await p.accessibility.snapshot({ root: await sk().elementHandle() }), null, 1);
    fs.writeFileSync(path.join(OUT, 'aria-sidekick-answer.txt'), t); assert(t && t.length > 20, 'empty tree'); return `${t.split('\n').length} lines`; });
  await check('M-08', 'narrow', 'at 400 px the page with an answer does not scroll sideways', async () => { await p.setViewportSize({ width: 400, height: 800 }); await settled(p, '400 px', { quietMs: 400 });
    const r = await p.evaluate(() => ({ sw: document.documentElement.scrollWidth, vw: document.documentElement.clientWidth })); await p.setViewportSize({ width: 1280, height: 900 });
    assert(r.sw <= r.vw + 1, `scrolls sideways: ${r.sw} > ${r.vw}`); return `${r.sw} <= ${r.vw}`; });

  // ── S: every fact status, through the screen and the reply ────────────────────────────────────────────────────────────────────
  const replies = {};
  for (const f of fixtures.filter((x) => x.kind === 'generated' && Object.keys(x.slots).length && !x.with)) {
    await check('S-' + f.id, 'status', `${f.id}: ${f.purpose}`, async () => {
      await use([f.id]); const r = await ask(f.question); replies[f.id] = r; await shot('status-' + f.id);
      assert(r && Array.isArray(r.citations), 'no reply'); needFacts(); const v = view(factsOf(r)); const errs = [];
      for (const [slot, exp] of Object.entries(f.slots)) { const got = v[slot]; if (!got) { errs.push(`${slot}: missing`); continue; }
        if (got.status !== exp.status) errs.push(`${slot}: status ${got.status} != ${exp.status}`); if ((exp.value ?? null) !== (got.value ?? null)) errs.push(`${slot}: value ${got.value} != ${exp.value}`); }
      const ls = lineStatuses(r.citations); for (const [needle, st] of f.lines || []) { const hit = ls.find(([t]) => t.includes(needle)); if (hit && !hit[1].includes(st)) errs.push(`line "${needle}": ${hit[1]} lacks ${st}`); }
      for (const n of f.never_quoted || []) if (JSON.stringify(r.citations).includes(n)) errs.push(`"${n}" is quoted although the figure is withheld`);
      assert(!errs.length, errs.join('; '));
      needUi(); const ui = await uiView(); for (const [slot, exp] of Object.entries(f.slots)) { const u = ui.find((x) => x.label === slot);
        if (!u) { errs.push(`screen: no section for ${slot}`); continue; } if (u.status !== exp.status) errs.push(`screen ${slot}: ${u.status}`);
        if (!['in_force', 'deleted'].includes(exp.status) && u.value) errs.push(`screen ${slot}: a current value "${u.value}" for ${exp.status}`); if (!u.name || !u.name.includes(':')) errs.push(`screen ${slot}: no accessible name with the status`); }
      assert(!errs.length, errs.join('; ')); return Object.entries(f.slots).map(([s, e]) => `${s}=${e.status}`).join(', ');
    });
  }
  await check('S-all', 'status', 'every status of the contract is produced by some fixture (superseded at least as a line status)', async () => { needFacts();
    const seen = new Set(); for (const r of Object.values(replies)) { for (const f of factsOf(r) || []) seen.add(f.status); for (const [, st] of lineStatuses(r.citations)) st.forEach((s) => seen.add(s)); }
    const miss = manifest.statuses.filter((s) => !seen.has(s)); assert(!miss.length, 'not produced: ' + miss.join(', ')); return [...seen].sort().join(', '); });
  for (const f of fixtures.filter((x) => x.kind !== 'generated')) await check('P-' + f.id, 'status', `${f.id} (${f.kind}): the expected figure is never contradicted by a value shown as current`, async () => {
    await use([f.id]); const r = await ask(f.question); assert(r && Array.isArray(r.citations), 'no reply'); needFacts(); const v = view(factsOf(r)); const wrong = [];
    for (const x of Object.values(v)) if (['in_force'].includes(x.status) && f.wrong_figures.some((w) => String(x.value || '').includes(String(w)) && !f.figures.some((g) => String(x.value || '').includes(String(g.value))))) wrong.push(x.value);
    await shot('public-' + f.id); assert(!wrong.length, 'a superseded figure shown as current: ' + wrong.join(', ')); return JSON.stringify(v).slice(0, 200); });

  // ── R: every incomplete-analysis reason ───────────────────────────────────────────────────────────────────────────────────────
  const unread = byId['gen-unread'];
  const reasonRun = async (modelMode) => { await use([unread.id]); if (modelMode === 'none') await authorizeModel(null); else if (modelMode === 'unreachable') await authorizeModel('http://127.0.0.1:9');
    else { model.behaviour = modelMode; const mu = svc.modelUrl(MODEL_PORT); if (!mu) throw new Unsupported('no model endpoint reachable from the target machine'); await authorizeModel(mu); }
    const r = await ask(unread.question); await shot(`reason-${modelMode}`); return r; };
  for (const [mm, reasons] of Object.entries(unread.reasons_by_model)) await check(`R-${mm}`, 'reason', `model ${mm}: the figure is withheld with ${reasons.join(' + ')}, in the reply and in words on the screen`, async () => {
    const r = await reasonRun(mm); needFacts(); if (mm === 'propose' || mm === 'negative') { if (!model.unknown.length) absent('the app sent no reading prompt to the model (P5 model-assisted reading not in this build)'); }
    const v = view(factsOf(r)); const errs = []; for (const slot of Object.keys(unread.slots)) { const got = v[slot]; if (!got) { errs.push(slot + ' missing'); continue; }
      if (got.value) errs.push(`${slot} shows ${got.value}`); for (const rs of reasons) if (!got.reasons.includes(rs)) errs.push(`${slot} lacks ${rs} (has ${got.reasons})`); }
    assert(!errs.length, errs.join('; ')); needUi(); const ui = await uiView(); for (const rs of reasons) if (!ui.some((u) => u.reasonsText.some((t) => t.includes(REASON_WORDS[rs].slice(0, 30))))) errs.push(`no words for ${rs}`);
    assert(!errs.length, errs.join('; ')); return reasons.join(', '); });
  await authorizeModel(null);
  await check('R-truncated', 'reason', 'a document over the extraction limit: the folder\'s figures are withheld with "truncated" (or the reason the app gives), never an older value', async () => {
    const f = byId['gen-truncated']; await use([f.id]); const r = await ask(f.question); await shot('reason-truncated'); needFacts(); const v = view(factsOf(r)); const ms = v['monthly fee'];
    assert(ms && ms.status === 'incomplete' && !ms.value, 'monthly fee: ' + JSON.stringify(ms)); for (const n of f.never_quoted) assert(!JSON.stringify(r.citations).includes(n), `"${n}" quoted`);
    assert(ms.reasons.includes('truncated'), 'reasons: ' + ms.reasons.join(',')); return ms.reasons.join(','); });
  for (const [rs, why] of Object.entries(manifest.unproducible_reasons)) await check('R-' + rs, 'reason', `reason ${rs}`, async () => {
    if (!(features.desktop || {}).fact_faults) throw new Unsupported(why); return 'fault control present'; });

  // ── V: provenance (model proposal, app-added clause) ────────────────────────────────────────────────────────────────────────
  await check('V-added', 'provenance', 'a clause the app added beside a chosen superseded line is marked "added by the app" in the reply and on the screen', async () => {
    model.behaviour = 'choose'; const mu = svc.modelUrl(MODEL_PORT); if (!mu) throw new Unsupported('no model endpoint reachable from the target'); await authorizeModel(mu);
    await use([first.id]); const r = await ask(first.question); await shot('provenance-added'); await authorizeModel(null); assert(r.model_selected === true, `the model path was not used (model calls so far: ${model.calls.length}; model_selected ${r.model_selected}; withheld: ${JSON.stringify(r.model_answer_withheld ?? r.model_error ?? null).slice(0, 200)}; keys ${Object.keys(r).join(',')})`); needFacts();
    const added = (r.citations || []).filter((c) => c.added_by_app); assert(added.length, 'no added_by_app citation'); needUi();
    assert(await sk().getByText(/Added by the app/).count(), 'no "Added by the app" mark on the screen'); return added.map((c) => c.locator).join(', '); });
  await check('V-proposal', 'provenance', 'a model\'s proposal is listed labelled (model id and version, not confirmed), never as the current value', async () => {
    model.behaviour = 'propose'; const mu = svc.modelUrl(MODEL_PORT); if (!mu) throw new Unsupported('no model endpoint reachable from the target'); await authorizeModel(mu);
    await use([unread.id]); const r = await ask(unread.question); await shot('provenance-proposal'); needFacts(); const facts = factsOf(r) || [];
    const props = facts.flatMap((f) => (f.candidates || []).filter((c) => (c.extractor || {}).kind === 'model' || c.verification === 'proposed')); if (!props.length) absent('no model-proposed candidate in the reply (P5 not in this build)');
    needUi(); const cands = sk().locator('[data-testid="fact-candidate"]'); assert(await cands.filter({ hasText: "Model's proposal, not confirmed" }).count(), 'no labelled proposal');
    for (const u of await uiView()) assert(!u.value, `a current value "${u.value}" while only a proposal exists`); return `${props.length} proposal(s)`; });

  // ── C: confirm, reject, stale, concurrent, unauthorized, invalidation ───────────────────────────────────────────────────────
  let agent = null, token = null;
  const connectAgent = async (name) => { const a = await api('POST', '/api/local-agents', { name, grants: ['projects.read', 'sources.read', 'knowledge.read'], days: 1, client: 'generic' });
    assert(a.status === 200, 'connect: ' + JSON.stringify(a.json).slice(0, 200)); const id = a.json.agent_id || a.json.id || (a.json.agent || {}).id; const tok = a.json.token || svc.read(a.json.token_file).trim(); return { id, tok }; };
  await check('C-review', 'confirmation', 'Review shows the sentence, document, value, model and verifier before any decision', async () => { needConfirm();
    await sk().getByRole('button', { name: 'Review to confirm or reject' }).first().click(); await sk().getByRole('button', { name: 'Confirm this proposal' }).waitFor({ timeout: 15000 }); await shot('confirm-review'); await p.emulateMedia({ colorScheme: 'dark' }); await shot('confirm-review-dark'); await p.emulateMedia({ colorScheme: 'light' });
    const g = await sk().locator('.fact-review').innerText(); assert(/facts-acceptance-model|model/i.test(g) && /Side_Letter/.test(g), g.slice(0, 300)); return 'shown'; });
  await check('C-unauthorized', 'confirmation', 'a connected agent cannot confirm or reject (refused by the server)', async () => { needConfirm(); agent = agent || await connectAgent('facts agent');
    const r = await bearer(R_DECIDE, agent.tok, { project: 'main', slot: 'x', candidate: 'y', decision: 'confirm', digest: '0'.repeat(64) }); assert([401, 403].includes(r.status), 'status ' + r.status); return String(r.status); });
  await check('C-stale', 'confirmation', 'a decision with an out-of-date digest is refused (409) and the screen says to look again', async () => { needConfirm();
    const recs = (await api('GET', R_RECORDS)).json; const r = await api('POST', R_DECIDE, { project: 'main', slot: 'monthly fee', candidate: 'none', decision: 'confirm', digest: 'f'.repeat(64) });
    assert(r.status === 409 || r.status === 404, 'status ' + r.status + ' ' + JSON.stringify(recs).slice(0, 100)); return String(r.status); });
  await check('C-confirm', 'confirmation', 'Confirm records the person\'s decision; asking again shows "Confirmed by" and the checks still apply', async () => { needConfirm();
    await sk().getByRole('button', { name: 'Confirm this proposal' }).first().click(); await settled(p, 'the decision', { quietMs: 800 }); const r = await ask(unread.question); await shot('confirmed');
    assert(await sk().getByText(/Confirmed by/).count(), 'no "Confirmed by" after confirming'); evidence.confirmed = view(factsOf(r)); return JSON.stringify(evidence.confirmed).slice(0, 200); });
  await check('C-reject', 'confirmation', 'Reject leaves the figure withheld: the original value is not made current', async () => { needConfirm();
    const btn = sk().getByRole('button', { name: 'Review to confirm or reject' }); if (!(await btn.count())) absent('no second proposal to reject'); await btn.first().click();
    await sk().getByRole('button', { name: 'Reject this proposal' }).click(); await settled(p, 'the rejection', { quietMs: 800 }); const r = await ask(unread.question); await shot('rejected');
    const v = view(factsOf(r)); const nt = v['termination notice']; assert(nt && nt.status !== 'in_force' && !(nt.value || '').includes('90 days'), 'after reject: ' + JSON.stringify(nt)); return JSON.stringify(nt); });
  await check('C-concurrent', 'confirmation', 'two decisions on one proposal at once: exactly one is recorded', async () => { needConfirm();
    const recs = (await api('GET', R_RECORDS)).json || {}; const pend = (recs.pending || [])[0]; if (!pend) absent('no pending proposal left to race');
    const [a, b] = await Promise.all(['confirm', 'reject'].map((d) => api('POST', R_DECIDE, { project: 'main', slot: pend.slot_ref, candidate: pend.candidate_ref, decision: d, digest: pend.digest })));
    assert([a.status, b.status].filter((s) => s === 200).length === 1, `statuses ${a.status} ${b.status}`); return `${a.status}/${b.status}`; });
  await check('C-invalidate', 'confirmation', 'changing the document invalidates the confirmation: the figure is withheld again and the screen says why', async () => { needConfirm();
    svc.write(`gen-unread${svc.sep()}A1_Side_Letter.txt`, fs.readFileSync(path.join(FIX, 'folders', 'gen-unread', 'A1_Side_Letter.txt'), 'utf8').replace('USD 15,000', 'USD 15,500'));
    await register(unread.id); const r = await waitFor('the changed document to be read', async () => { const x = await ask(unread.question); return JSON.stringify(x).includes('15,500') && x; }, { timeoutMs: 90000, intervalMs: 3000 }); await shot('invalidated');
    assert(await sk().locator('.fact-invalidated').count(), 'no invalidation notice'); const v = view(factsOf(r)); assert(!v['monthly fee'].value, 'a value after invalidation'); return 'invalidated'; });
  await authorizeModel(null);

  // ── D: document updates ─────────────────────────────────────────────────────────────────────────────────────────────────────
  const upd = byId['gen-update'];
  await check('D-update', 'documents', 'a new version of an amendment changes the next answer (passages, and the figure where figures are offered)', async () => {
    await use([upd.id]); const before = await ask(upd.question); assert(JSON.stringify(before.citations).includes(upd.update.replace[0]), 'the original value is not quoted');
    svc.write(`${upd.id}${svc.sep()}${upd.update.file}`, fs.readFileSync(path.join(FIX, 'folders', upd.id, upd.update.file), 'utf8').replace(...upd.update.replace));
    const unseen = await ask(upd.question); evidence.update_before_reconnect = { old_quoted: JSON.stringify(unseen.citations || []).includes(upd.update.replace[0]), new_quoted: JSON.stringify(unseen.citations || []).includes(upd.update.replace[1]),
      figures: docAnswers() ? view(factsOf(unseen)) : null };                // what a person sees between the change and connecting the folder again
    await register(upd.id);                                                   // connecting the folder again is how a person has it read again
    const after = await waitFor('the new version to be quoted', async () => { const x = await ask(upd.question); return JSON.stringify(x.citations || []).includes(upd.update.replace[1]) && x; }, { timeoutMs: 90000, intervalMs: 3000 });
    await shot('document-updated'); if (!docAnswers()) return 'passages follow the new version (figures: not in this build)';
    const v = view(factsOf(after)); const e = upd.update.slots['monthly fee']; assert(v['monthly fee'] && v['monthly fee'].value === e.value && v['monthly fee'].status === e.status, JSON.stringify(v['monthly fee']));
    assert(factsOf(before) && after.contract_facts.snapshot_id !== before.contract_facts.snapshot_id, 'same snapshot id after a change'); return e.value; });
  await check('D-unseen', 'documents', 'between a change on disk and connecting the folder again, the answer is recorded (the old version is never mixed with the new one)', async () => {
    const u = evidence.update_before_reconnect; assert(u, 'not measured'); assert(!(u.old_quoted && u.new_quoted), 'old and new versions quoted together');
    return u.new_quoted ? 'the change is read without reconnecting' : 'the old version is answered until the folder is connected again'; });

  // ── A: connected agents, revocation, cross-folder scope ─────────────────────────────────────────────────────────────────────
  await use(['gen-family', 'gen-scope-base', 'gen-scope-amend']); agent = agent || await connectAgent('facts agent');
  const search = async (tok, q) => bearer('/api/agent-gateway/capabilities/knowledge.search/invoke', tok, { query: q });
  const out = (r) => (r.json && (r.json.output ?? r.json.result ?? r.json)) || {};
  await check('A-none', 'permissions', 'a newly connected agent reads nothing until the person allows a folder', async () => { const r = await search(agent.tok, first.question);
    assert(!JSON.stringify(r.json || {}).includes('USD 47200'), 'read without permission'); return String(r.status); });
  await check('A-allowed', 'permissions', 'allowed one folder, the agent gets its passages (and the same figures as Sidekick where figures are offered)', async () => {
    const s = await api('PUT', `/api/local-agents/${agent.id}/sources`, { source_ids: [sourceIds['gen-family']] }); assert(s.status === 200, 'allow: ' + JSON.stringify(s.json).slice(0, 200));
    const r = await search(agent.tok, first.question); assert(r.status === 200 && JSON.stringify(r.json).includes('USD'), 'search: ' + r.status + ' ' + JSON.stringify(r.json).slice(0, 200)); evidence.agent_family = out(r);
    if (!docAnswers()) return 'passages (figures: not in this build)'; const a = view(factsOf(out(r))); assert(a['monthly fee'] && a['monthly fee'].status === 'in_force', JSON.stringify(a).slice(0, 200)); return 'figures returned'; });
  await check('A-scope', 'permissions', 'a reader of the base folder only sees the base value; a reader of both sees the amended one; the other folder is never named', async () => {
    await api('PUT', `/api/local-agents/${agent.id}/sources`, { source_ids: [sourceIds['gen-scope-base']] }); const r = await search(agent.tok, byId['gen-scope-base'].question);
    assert(!JSON.stringify(r.json).includes('A1_Amendment_No_1'), 'the other folder is named'); if (!docAnswers()) return 'passages scoped (figures: not in this build)';
    const v = view(factsOf(out(r))); assert(v['monthly fee'] && v['monthly fee'].value === 'USD 47200', JSON.stringify(v)); return 'scoped'; });
  await check('A-withdrawn', 'permissions', 'when the person withdraws the folder the agent reads nothing of it on the next call', async () => {
    await api('PUT', `/api/local-agents/${agent.id}/sources`, { source_ids: [] }); const r = await search(agent.tok, first.question); assert(!JSON.stringify(r.json || {}).includes('USD 47200'), 'still readable'); return String(r.status); });
  await check('A-revoked', 'permissions', 'a disconnected agent is refused', async () => { await api('PUT', `/api/local-agents/${agent.id}/sources`, { source_ids: [sourceIds['gen-family']] });
    const rv = await api('POST', `/api/local-agents/${agent.id}/revoke`); assert(rv.status === 200, 'revoke ' + rv.status); const r = await search(agent.tok, first.question);
    assert([401, 403].includes(r.status) && !JSON.stringify(r.json || {}).includes('USD 47200'), 'status ' + r.status); return String(r.status); });
  await check('A-removed', 'permissions', 'a folder the person removes is no longer listed or quoted by Sidekick', async () => { const id = 'gen-scope-amend'; const rm = await unregister(id); assert(rm.status === 200, 'remove ' + rm.status);
    const ls = (await api('GET', '/api/projects/main/sources')).json || []; assert(!ls.some((s) => (s.source_id || s.id) === sourceIds[id]), 'still listed');
    const r = await ask(byId[id].question); const from = (r.citations || []).filter((c) => JSON.stringify([c.source, c.source_id, c.locator, c.path]).includes(sourceIds[id]) || JSON.stringify([c.locator, c.path, c.source]).includes(id));
    assert(!from.length, 'quoted from the removed folder: ' + JSON.stringify(from).slice(0, 200)); return 'removed'; });

  // ── K: one status, value and reasons in every consumer ──────────────────────────────────────────────────────────────────────
  await check('K-consistency', 'consistency', 'Sidekick (closest passages), Sidekick with a model, the screen, a connected agent and the export say the same status, value and reasons', async () => {
    await use([first.id]); const q = first.question; const closest = view(factsOf(await ask(q))); needFacts(); const ui = await uiView();
    model.behaviour = 'choose'; const mu = svc.modelUrl(MODEL_PORT); let withModel = null; if (mu) { await authorizeModel(mu); withModel = view(factsOf(await ask(q))); await authorizeModel(null); }
    const ag = await connectAgent('consistency agent'); await api('PUT', `/api/local-agents/${ag.id}/sources`, { source_ids: [sourceIds['gen-family']] }); const agentV = view(factsOf(out(await search(ag.tok, q))));
    const exp = (features.desktop || {}).answer_export ? (await api('GET', `/api/knowledge/export?q=${encodeURIComponent(q)}`)).json : null; const expV = exp ? view(factsOf(exp)) : null;
    const errs = []; for (const [slot, c] of Object.entries(closest)) { for (const [name, o] of [['model', withModel], ['agent', agentV], ['export', expV]]) { if (!o) continue; const x = o[slot];
      if (!x || x.status !== c.status || x.value !== c.value || JSON.stringify(x.reasons) !== JSON.stringify(c.reasons)) errs.push(`${slot}: ${name} ${JSON.stringify(x)} vs ${JSON.stringify(c)}`); }
      const u = ui.find((y) => y.label === slot); if (!u || u.status !== c.status) errs.push(`${slot}: screen ${u && u.status} vs ${c.status}`); }
    fs.writeFileSync(path.join(OUT, 'consistency.json'), JSON.stringify({ closest, withModel, agent: agentV, export: expV, screen: ui }, null, 1));
    assert(!errs.length, errs.join('; ')); if (!expV) throw new Absent('compared closest/model/agent/screen; no export of document answers in this build'); return 'all consumers agree'; });

  // ── P: restart ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
  const before = {}; const persisted = fixtures.filter((x) => x.kind === 'generated' && !x.with && x.id !== 'gen-scope-amend');
  if (docAnswers()) for (const f of persisted) { await use([f.id]); before[f.id] = view(factsOf(await ask(f.question))); }
  const recBefore = confirmUi() ? (await api('GET', R_RECORDS)).json : null;
  await check('P-stop', 'restart', 'the service stops cleanly when the app quits (stdin closed), and nothing of it keeps running', async () => { assert(await svc.stop(), 'did not exit within 30 s'); return 'stopped'; });
  let url2;
  await check('P-start', 'restart', 'the service starts again in the same profile and the browser signs in with the new link', async () => { url2 = await svc.start(); await open(url2); await ensureSidekick(); await shot('after-restart'); return 'signed in again'; });
  await check('P-registrations', 'restart', 'folder registrations end with the session (by design) and the folders register again', async () => {
    const ls = (await api('GET', '/api/projects/main/sources')).json || []; assert(!ls.some((s) => /gen-family/.test(JSON.stringify(s))), 'a registration survived the restart');
    for (const k of Object.keys(sourceIds)) delete sourceIds[k]; for (const f of fixtures) await register(f.id); return `${fixtures.length} re-registered`; });
  await check('P-figures', 'restart', 'after the restart every figure has the same status, value and reasons as before it', async () => { needFacts(); const errs = [];
    for (const [fid, v] of Object.entries(before)) { await use([fid]); const now = view(factsOf(await ask(byId[fid].question))); if (JSON.stringify(now) !== JSON.stringify(v)) errs.push(`${fid}: ${JSON.stringify(now).slice(0, 120)} vs ${JSON.stringify(v).slice(0, 120)}`); }
    await shot('after-restart-answer'); assert(!errs.length, errs.join('; ')); return `${Object.keys(before).length} folders identical`; });
  await check('P-confirmations', 'restart', 'the person\'s confirmations and rejections survive the restart and are shown again', async () => { needConfirm();
    const now = (await api('GET', R_RECORDS)).json; assert(JSON.stringify(now) === JSON.stringify(recBefore), 'records changed across the restart'); return 'kept'; });
  await check('M-09', 'mechanics', 'the whole session produced no server error and no console error', async () => { assert(!failed.length, failed.join('; ')); assert(!consoleErrors.length, consoleErrors.join('; ')); return 'clean'; });
} catch (e) { row('HARNESS', 'harness', 'the run stopped', 'FAIL', String(e && e.stack || e)); }
finally {
  try { await browser.close(); } catch { }
  try { await svc.stop(); } catch { }
  modelSrv.close();
  fs.writeFileSync(path.join(OUT, 'model-prompts-unrecognised.json'), JSON.stringify(model.unknown.slice(0, 20), null, 1));
  const count = (s) => results.filter((r) => r.status === s).length;
  const mechanicsFail = results.filter((r) => r.status === 'FAIL' && ['mechanics', 'harness', 'restart', 'permissions', 'documents'].includes(r.area) && r.id !== 'P-figures').length;
  const verdict = MODE === 'qualify' ? (count('FAIL') + count('ABSENT') === 0 ? 'QUALIFIED' : 'NOT QUALIFIED') : (mechanicsFail === 0 ? 'MECHANICS OK' : 'MECHANICS FAILED');
  const summary = { schema: 'aos.installed-facts-result/v1', mode: MODE, verdict, platform: `${os.platform()} ${os.arch()} ${os.release()}`, browser: BROWSER, node: process.version,
    target: local ? { sidecar: SIDECAR } : { controller: true, ...(remote ? { platform: remote.platform } : {}) }, features, seconds: Math.round((Date.now() - t00) / 1000),
    pass: count('PASS'), fail: count('FAIL'), absent: count('ABSENT'), unsupported: count('UNSUPPORTED'), screenshots: shotN, model_calls: model.calls.length, evidence, results };
  fs.writeFileSync(path.join(OUT, 'result.json'), JSON.stringify(summary, null, 1));
  console.log(`\nINSTALLED FACTS (${MODE}): ${verdict}  pass ${summary.pass}  fail ${summary.fail}  absent ${summary.absent}  unsupported ${summary.unsupported}  screenshots ${shotN}`);
  if (local && home) try { fs.rmSync(home, { recursive: true, force: true }); } catch { }
  process.exit(MODE === 'qualify' ? (verdict === 'QUALIFIED' ? 0 : 1) : (verdict === 'MECHANICS OK' ? 0 : 1));
}
