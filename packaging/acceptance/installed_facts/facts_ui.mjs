// Contract figures in the INSTALLED desktop app: every fact status and analysis reason, model-proposal and app-added provenance, confirm /
// reject / stale / concurrent / unauthorized / invalidation, light and dark, a narrow window, accessibility, restarts, document updates,
// permission revocation, and the same status, value and reasons in Sidekick, the closest passages, a connected agent and the export. Driven in a
// real browser against the installed sidecar (the service the launcher's "Start & open" runs), with the fixture folders of fixtures.py.
//
//   node facts_ui.mjs --sidecar <installed redevops-sidecar> --fixtures <dir with fixtures.json> --out <evidence dir> [--mode dryrun|qualify]
//                     [--model-replay <dir>]           with AA_MODEL=replay
//   node facts_ui.mjs --controller "<command>" ...      the service runs on another machine; see README.md (controller protocol)
//   AA_MODEL=stub|replay|live (default stub). qualify refuses stub. live: AA_MODEL_LIVE_URL, the authorized local Qwen endpoint.
//   --fault-sidecar <path> --fault-build-id <id>: the fault-injection TEST build (packaging/build-sidecar.sh with REDEVOPS_TEST_FAULT_BUILD=1;
//     the same source, a different binary) runs the timeout / not_processed rows through its POST /api/test/fact-faults; without it they are
//     UNSUPPORTED. --build-id <id>: the production build's id; result.json ties each id to its binary's sha256 and the version it reports.
//   replay: --model-replay <dir> recorded by P5 from the real local Qwen, looked up by P5's pinned key function
//     (context_runtime.contracts.relations.request_key, through one long-lived `python -I key_helper.py`); index.json carries the model,
//     the source run and a manifest digest, all verified. Line-choosing prompts (agentic-os's own answer model, the person-authorized
//     model-egress endpoint) are not in the recordings: they go to the live endpoint when AA_MODEL_LIVE_URL is set.
//   live: AA_MODEL_LIVE_URL must be exactly the approved endpoint AA_MODEL_LIVE_ENDPOINT (host:port, an IP literal); 8010 and 8011, which
//     fall back to Grok, are always refused. A row counts as live only for a 2xx chat completion answered by the Qwen model.
//   AA_LIVE_GATE=host (CI): the live_gate rows of rows.json are recorded HOST-GATE; the best verdict is QUALIFIED_EXCEPT_LIVE_GATE.
//   AA_DA4_BASELINE / AA_DA4_BASELINE_SHA256: P5's measured baseline (owner decision D-A4: no regression) and its pinned digest; the
//     correct count of each public/pack dataset must reach its baseline. Missing or mismatched: P-aggregate fails.
//   AA_MODEL_REPLAY_MANIFEST: the replay manifest digest from P5's record (pinned); AA_MODEL_QWEN_ID: required in qualify.
//   needs: playwright (or @playwright/test) and axe-core resolvable from $PW_ROOT; AA_BROWSER=chromium|webkit (default chromium)
//
// Row statuses: PASS, FAIL, ABSENT (the build does not offer what the row checks), UNSUPPORTED (cannot be exercised here; reason recorded),
// HOST-GATE (CI only). --mode dryrun passes when the mechanics, document, permission and restart rows pass. --mode qualify passes only when
// every row of rows.json ran and passed: no FAIL, no ABSENT, no UNSUPPORTED outside qualify_allowlist.json (entries need an owner and the exact
// reason), no unrecognised model prompt, never the stub, every live_gate row answered live, and --build-id given.
import { createRequire } from 'node:module';
import { spawn, spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import http from 'node:http'; import net from 'node:net'; import readline from 'node:readline';
import os from 'node:os'; import fs from 'node:fs'; import path from 'node:path'; import { fileURLToPath } from 'node:url';
import { waitFor, watch, settled, exited } from '../waits.mjs';
import { canon, outcomeOf, refusalCode, coverageErrors, reasonsOf, valueOf, view, viewWithTerms, proposalsOf, liveCreditable, replayManifestDigest, decisionBody, hostedCoverage, verdictOf, shippedSidecar, WITHHELD_WORDS, faultWithheldErrors } from './lib.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const argv = process.argv.slice(2); const arg = (k, d) => { const i = argv.indexOf(k); return i >= 0 ? argv[i + 1] : d; };
const SIDECAR = arg('--sidecar'), CONTROLLER = arg('--controller'), FIX = arg('--fixtures'), OUT = arg('--out'), MODE = arg('--mode', 'dryrun');
const REPLAY_DIR = arg('--model-replay'); const MODEL_KIND = process.env.AA_MODEL || 'stub';
const BROWSER = process.env.AA_BROWSER || 'chromium';
const FAULT_SIDECAR = arg('--fault-sidecar'), BUILD_ID = arg('--build-id', ''), FAULT_BUILD_ID = arg('--fault-build-id', '');
// each build's identity comes from its own build manifest (packaging/dist/build-manifest.json, written when it was built): the sidecar's sha256,
// the commit and the app version. A digest computed from the file under test is a measurement, never a pin.
const BUILD_MANIFEST = arg('--build-manifest'), FAULT_BUILD_MANIFEST = arg('--fault-build-manifest'), FIXTURES_SHA = arg('--fixtures-sha256', '');
if ((!SIDECAR && !CONTROLLER) || !FIX || !OUT || !['dryrun', 'qualify'].includes(MODE) || !['stub', 'replay', 'live'].includes(MODEL_KIND)) {
  console.error('usage: see the header of facts_ui.mjs'); process.exit(2); }
fs.mkdirSync(path.join(OUT, 'screens'), { recursive: true });
fs.rmSync(path.join(OUT, 'result.json'), { force: true });                // a result from an earlier run is never mistaken for this one's
const SHOTS = path.join(OUT, 'screens');
const INVENTORY = JSON.parse(fs.readFileSync(path.join(HERE, 'rows.json'), 'utf8')).rows;
// an allow-list entry is {id, reason, owner}: it covers a row only when the row's recorded UNSUPPORTED reason is exactly that reason
const ALLOW = JSON.parse(fs.readFileSync(path.join(HERE, 'qualify_allowlist.json'), 'utf8')).unsupported.filter((x) => x && x.id && x.reason && x.owner);
const ROWS = JSON.parse(fs.readFileSync(path.join(HERE, 'rows.json'), 'utf8'));
const LIVE_GATE = ROWS.live_gate || [], LIVE_EXEMPT = ROWS.live_gate_exempt || [], HOST_DEPENDENTS = ROWS.host_gate_dependents || [];
const HOST_GATE_ONLY = process.env.AA_LIVE_GATE === 'host';        // CI: the live local-Qwen rows run on the host runner, not here
if (HOST_GATE_ONLY && process.env.GITHUB_ACTIONS !== 'true') { console.error('AA_LIVE_GATE=host is for a CI runner only (GITHUB_ACTIONS=true)'); process.exit(2); }

// ── rows ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
const results = []; const t00 = Date.now(); let shotN = 0;
const row = (id, area, name, status, detail = '', extra = {}) => { results.push({ id, area, name, status, detail: String(detail ?? '').slice(0, 800), ...extra });
  console.log(`${status.padEnd(12)}${id} ${name}${detail ? '  | ' + String(detail).slice(0, 260).replace(/\n/g, ' / ') : ''}`); };
class Absent extends Error {} class Unsupported extends Error {}
const assert = (c, m) => { if (!c) throw new Error(m); };
const absent = (m) => { throw new Absent(m); };
let rowCtx = { id: 0, models: new Set(), unknown: [], expected: [] }; const expectedErrors = []; let rowSeq = 0; const credits = new Map();   // row seq -> Set of models that really answered
const BUDGET = { mechanics: 300000, status: 300000, reason: 420000, provenance: 420000, confirmation: 480000, documents: 360000, permissions: 300000, consistency: 420000, restart: 600000 };
const credit = (rid, what) => { if (!credits.has(rid)) credits.set(rid, new Set()); credits.get(rid).add(what); };
const check = async (id, area, name, fn) => { const t = Date.now(); rowCtx = { id: ++rowSeq, models: new Set(), unknown: [], expected: [] }; const budget = BUDGET[area] || 300000; let timer;
  const modelOf = (c) => [...new Set([...c.models, ...(credits.get(c.id) || [])])].sort().join('+') || 'none'; const ctxNow = rowCtx;
  if (HOST_GATE_ONLY && (LIVE_GATE.includes(id) || HOST_DEPENDENTS.includes(id))) { row(id, area, name, 'HOST-GATE', LIVE_GATE.includes(id) ? 'runs in the live local-Qwen gate on the host runner' : 'depends on a live-gate row; runs on the host runner', { ms: 0, model: 'none' }); return false; }
  try {
    const d = await Promise.race([fn(), new Promise((_, rej) => { timer = setTimeout(async () => {
      rej(new Error(`over this row's time budget (${budget / 1000} s)`));
      try { if (ctx) await ctx.close(); } catch { }                                  // stops whatever the row was still doing in the page
      try { if (currentUrl) await open(currentUrl); } catch { } }, budget); })]);
    if (MODE === 'qualify' && unknownRows.has(ctxNow.id)) throw new Error('the model received prompt(s) the replay does not hold (model-prompts-unrecognised.json)');
    row(id, area, name, 'PASS', d, { ms: Date.now() - t, model: modelOf(ctxNow) }); return true;
  } catch (e) { const st = e instanceof Absent ? 'ABSENT' : e instanceof Unsupported ? 'UNSUPPORTED' : 'FAIL';
    row(id, area, name, st, e && e.message || e, { ms: Date.now() - t, model: modelOf(ctxNow) }); return false; }
  finally { clearTimeout(timer); } };

// ── session-wide error collection (every page, every direct request, the service itself) ──────────────────────────────────────────
const consoleErrors = [], failed = [];
let origin = '';
const raw = async (route, init = {}) => { try { const r = await fetch(origin + route, init); if (r.status >= 500) failed.push(`${r.status} ${init.method || 'GET'} ${route} (direct)`);
  let j = null; try { j = await r.json(); } catch { } return { status: r.status, json: j }; } catch (e) { failed.push(`network ${route}: ${e.message}`); return { status: 0, json: null }; } };
const bearer = (route, token, body) => raw(route, { method: 'POST', headers: { 'content-type': 'application/json', authorization: 'Bearer ' + token }, body: JSON.stringify(body) });

// ── the service: local (this machine) or through a controller ──────────────────────────────────────────────────────────────────────
const local = !CONTROLLER;
const PORT = 29000 + Math.floor(Math.random() * 900);                // never the app's default port: a person's own copy may be running
const home = local ? fs.mkdtempSync(path.join(os.tmpdir(), 'aa-facts-')) : null;
const faultHome = local ? fs.mkdtempSync(path.join(os.tmpdir(), 'aa-facts-fault-')) : null;   // the fault build never shares the production profile
if (local && (path.resolve(home) === path.resolve(os.homedir()) || path.resolve(os.homedir()).startsWith(path.resolve(home)))) { console.error('the throwaway profile is the real home'); process.exit(9); }
const ctlRun = (args, input) => spawnSync('/bin/sh', ['-c', CONTROLLER + ' "$@"', 'controller', ...args], { encoding: 'utf8', input, maxBuffer: 64 << 20, timeout: 900000 });
const ctl = (verb, ...a) => { const r = ctlRun([verb, ...a]);
  if (r.status !== 0) throw new Error(`controller ${verb}: exit ${r.status}: ${(r.stderr || r.stdout || '').slice(-500)}`); return r.stdout; };
const redact = (t) => String(t).replace(/#lc=[A-Za-z0-9_-]+/g, '#lc=<redacted>');
let proc = null, svcLog = '', remote = null, stopping = false;
let svcDown = true;                     // from a deliberate stop until a new page has signed in: the old page's polls are expected to fail
const svc = {
  variant: 'production',
  async start(extraEnv = {}, variant = 'production') { this.variant = variant;
    if (!local) { remote = JSON.parse(ctl('start', JSON.stringify(extraEnv), variant)); assert((remote.variant || 'production') === variant, `the controller started ${remote.variant || 'production'}, not ${variant}`); return remote.url; }
    const h = variant === 'fault' ? faultHome : home;
    const env = { PATH: process.env.PATH, HOME: h, USERPROFILE: h, LOCALAPPDATA: path.join(h, 'Local'), APPDATA: path.join(h, 'AppData'),
      XDG_STATE_HOME: path.join(h, 'state'), XDG_DATA_HOME: path.join(h, 'share'), XDG_CONFIG_HOME: path.join(h, 'config'),
      TMPDIR: process.env.TMPDIR || os.tmpdir(), TEMP: process.env.TEMP || os.tmpdir(), TMP: process.env.TMP || os.tmpdir(), SYSTEMROOT: process.env.SYSTEMROOT || '',
      LANG: 'C.UTF-8', PROJECTS_PORT: String(PORT), AGENTIC_OS_DOCUMENT_ANSWERS: '1', REDEVOPS_SECRETS_NO_KEYRING: '1', PYTHON_KEYRING_BACKEND: 'keyring.backends.null.Keyring', ...extraEnv };
    svcLog = ''; stopping = false; proc = spawn(variant === 'fault' ? FAULT_SIDECAR : SIDECAR, ['serve', '--exit-on-stdin-eof'], { env, stdio: ['pipe', 'pipe', 'pipe'], cwd: h });
    proc.stdout.on('data', (d) => svcLog += d); proc.stderr.on('data', (d) => svcLog += d);
    proc.on('exit', (code, sig) => { if (!stopping) failed.push(`the service exited by itself (code ${code}, signal ${sig})`); });
    return await waitFor('the sign-in link the service prints', () => { if (proc.exitCode !== null) throw new Error('the service exited: ' + redact(svcLog.slice(-600))); const m = svcLog.match(/https?:\/\/127\.0\.0\.1:\d+\/#lc=[A-Za-z0-9_-]+/); return m && m[0]; }, { timeoutMs: 180000, intervalMs: 300 });
  },
  async stop() {
    svcDown = true;
    if (!local) { if (!remote) return true; stopping = true; try { fs.appendFileSync(path.join(OUT, 'service.log'), redact(ctl('log'))); } catch (e) { failed.push('service log not fetched: ' + e.message); } ctl('stop'); remote = null; return true; }
    if (!proc) return true; stopping = true; try { proc.stdin.end(); } catch { }
    const ok = await exited(proc, { timeoutMs: 30000 }); if (!ok) { try { proc.kill(); } catch { } await exited(proc, { timeoutMs: 15000 }); }
    fs.appendFileSync(path.join(OUT, 'service.log'), redact(svcLog)); proc = null; return ok;
  },
  docsRoot() { return local ? path.join(this.variant === 'fault' ? faultHome : home, 'contracts') : remote.docs_root; },
  sep() { return local ? path.sep : (remote.sep || '\\'); },
  push(localDir) { if (local) { fs.cpSync(localDir, this.docsRoot(), { recursive: true }); return; } ctl('push', localDir); },
  write(rel, text) { if (local) { fs.writeFileSync(path.join(this.docsRoot(), rel), text); return; } const r = ctlRun(['write', rel], text); if (r.status !== 0) throw new Error('controller write: ' + (r.stderr || r.stdout).slice(-300)); },
  read(abs) { return local ? fs.readFileSync(abs, 'utf8') : ctl('read', abs); },
  modelUrl(port) { return local ? `http://127.0.0.1:${port}` : (remote && remote.model_host && process.env.AA_MODEL_BIND ? `http://${remote.model_host}:${port}` : null); },
};
const builds = { production: { id: BUILD_ID || null }, qualification_fault_variant: { id: FAULT_BUILD_ID || null } };
// what judged this run: the harness commit and the digests of its gate files
const fileSha = (f) => { try { return createHash('sha256').update(fs.readFileSync(f)).digest('hex'); } catch { return null; } };
const HARNESS = { scope: 'installed_facts/, waits.mjs, functional_pack/', commit: (() => { const r = spawnSync('git', ['-C', HERE, 'rev-parse', 'HEAD'], { encoding: 'utf8' }); return r.status === 0 ? r.stdout.trim() : (process.env.AA_HARNESS_SHA || null); })(),
  // where the harness runs without its git checkout (a container), the runner states both from the checkout it mounted
  // clean means: the harness and everything it reads from the repository (this folder, the waits it imports, the public pack's cases and documents)
  dirty: (() => { const r = spawnSync('git', ['-C', HERE, 'status', '--porcelain', '--', '.', '../waits.mjs', '../functional_pack'], { encoding: 'utf8' }); return r.status === 0 ? r.stdout.trim().length > 0 : (process.env.AA_HARNESS_DIRTY === '0' ? false : process.env.AA_HARNESS_DIRTY === '1' ? true : null); })(),
  rows_sha256: fileSha(path.join(HERE, 'rows.json')), allowlist_sha256: fileSha(path.join(HERE, 'qualify_allowlist.json')), facts_ui_sha256: fileSha(path.join(HERE, 'facts_ui.mjs')),
  lib_sha256: fileSha(path.join(HERE, 'lib.mjs')) };
// where the production build manifest came from: a packaging run's artefact, by run id, with the digest recorded at download
const BUILD_MANIFEST_SOURCE = arg('--build-manifest-source', '');
const fromManifest = (file) => { if (!file) return null; const m = JSON.parse(fs.readFileSync(file, 'utf8')); const side = ((m.artifacts || {}).sidecar || {});
  return { sha256: String(side.sha256 || '').toLowerCase() || null, commit: (m.source || {}).commit || null, version: (m.identity || {}).version || null,
    manifest_sha256: createHash('sha256').update(fs.readFileSync(file)).digest('hex'), shipped: (sha) => shippedSidecar(m, sha) }; };
builds.production.pinned = fromManifest(BUILD_MANIFEST); builds.qualification_fault_variant.pinned = fromManifest(FAULT_BUILD_MANIFEST);
const sha256File = (f) => { try { return createHash('sha256').update(fs.readFileSync(f)).digest('hex'); } catch { return null; } };
// what the build itself says it is (its /api/version where it has one, else the version line it prints), with the binary's digest
const describeBuild = async (which, bin) => { const b = builds[which];
  const envV = which === 'production' ? process.env.AA_APP_VERSION : process.env.AA_FAULT_APP_VERSION; if (envV) b.app_version = envV;   // from the package (Info.plist, dpkg, ProductVersion)
  if (local && bin) b.sha256 = sha256File(bin); else if (remote) { b.sha256 = remote.sha256 || null; b.app_version = remote.version || null; }
  try { const v = await raw('/api/version'); if (v.status === 200 && v.json) b.app_version = v.json.version || JSON.stringify(v.json).slice(0, 120); } catch { }   // outside the page: a 404 here is not the app's
  const pinSha = (b.pinned || {}).sha256 || null; const as = pinSha && b.pinned.shipped ? b.pinned.shipped(b.sha256) : null;
  b.sha256_pinned = as ? b.sha256 : pinSha; if (as) b.pinned_as = as;   // the frozen sidecar, or the copy of it a bundle of the same build shipped
  if (pinSha) assert(b.sha256 === pinSha || as, `${which}: the binary (${b.sha256}) is not the build ${b.id} its manifest names (${pinSha})`);
  if (!b.app_version) { const m = (svcLog || '').match(/(?:agentic[- ]os|version)[^\n]{0,40}?(\d+\.\d+\.\d+[\w.+-]*)/i); b.app_version = m ? m[1] : null; } };
const killChild = () => { if (proc && proc.exitCode === null) { stopping = true; try { proc.kill(); } catch { } } };
process.on('exit', killChild);
// interrupted: the result is still written (the run is NOT QUALIFIED / MECHANICS FAILED, with the signal named)
for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => { row('HARNESS-SIGNAL', 'harness', 'the run was interrupted', 'FAIL', sig); killChild(); finalize().catch(() => process.exit(130)); });

// ── the model the app may be authorized to use: stub (dry runs only), replay (P5's recorded real-model answers), live (local Qwen, proxied) ─
const model = { name: 'facts-acceptance-model', calls: 0, unknownAll: [], lines: true };
const digestOf = (j) => createHash('sha256').update(canon({ model: j.model, messages: j.messages }), 'utf8').digest('hex');   // evidence only
let replay = null, liveUrl = null, LIVE_QWEN = '';
// P5's own cache key, pinned (key_helper.py imports only that function), computed by one long-lived `python -I key_helper.py`
const KEY_FUNCTION = 'context_runtime.contracts.relations:request_key';
let keyProc = null; const keyWaiters = [];
const startKeyHelper = async (indexFile) => { keyProc = spawn(process.env.AA_PYTHON || 'python3', ['-I', path.join(HERE, 'key_helper.py'), indexFile], { stdio: ['pipe', 'pipe', 'pipe'] });
  let err = ''; keyProc.stderr.on('data', (d) => err += d); const rl = readline.createInterface({ input: keyProc.stdout });
  const ready = new Promise((res, rej) => { keyProc.once('exit', (c) => rej(new Error(`the key helper exited (${c}): ${err.slice(-300)}`)));
    rl.once('line', (l) => { try { const m = JSON.parse(l); if (m.ready === KEY_FUNCTION) res(); else rej(new Error('the key helper is not the pinned one: ' + l)); } catch (e) { rej(e); } }); });
  await ready; rl.on('line', (l) => { const w = keyWaiters.shift(); if (w) { try { const m = JSON.parse(l); m.key ? w.res(m.key) : w.rej(new Error(m.error || 'no key')); } catch (e) { w.rej(e); } } }); };
// the request as the model saw it: the fields P5's request_key takes from it (the rest of the key comes from the replay's index)
const requestKey = (j) => new Promise((res, rej) => { if (!keyProc || keyProc.exitCode !== null) return rej(new Error('the key helper is not running')); keyWaiters.push({ res, rej });
  keyProc.stdin.write(JSON.stringify({ model: j.model, messages: j.messages, response_format: j.response_format ?? null, max_tokens: j.max_tokens ?? null,
    temperature: j.temperature ?? null, seed: j.seed ?? null, chat_template_kwargs: j.chat_template_kwargs ?? null }) + '\n'); });
const isLinePrompt = (text) => /identifiers of the lines|\{"lines"/.test(text);
// forwarded to the live endpoint with redirects refused; credited to the row that sent it only for a 2xx chat completion by the Qwen model
const forward = async (req, b, res, rid) => { const r = await fetch(liveUrl.replace(/\/$/, '') + req.url, { method: req.method, redirect: 'manual', headers: { 'content-type': 'application/json' }, body: req.method === 'GET' ? undefined : b });
  model.calls++; const buf = Buffer.from(await r.arrayBuffer());
  if (r.status >= 300 && r.status < 400) { res.writeHead(502, { 'content-type': 'application/json' }); return res.end(JSON.stringify({ error: 'the live endpoint redirected; refused' })); }
  if (liveCreditable(r.status, req.url, buf.toString('utf8'), LIVE_QWEN)) credit(rid, 'live');
  res.writeHead(r.status, { 'content-type': 'application/json' }); res.end(buf); };
const unknown = (text, j, rid) => { const u = { row: rid, digest: digestOf(j), prompt: text.slice(0, 4000) }; unknownRows.add(rid); model.unknownAll.push(u); };
const unknownRows = new Set();
const modelSrv = http.createServer((req, res) => { const rid = rowCtx.id; let b = ''; req.on('data', (d) => b += d); req.on('end', async () => {
  const send = (code, o) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(JSON.stringify(o)); };
  if (liveUrl && !replay) {                       // live: forwarded as it came, answered as the model answered
    try { await forward(req, b, res, rid); } catch (e) { send(502, { error: String(e.message) }); } return; }
  if (req.url.endsWith('/models')) return send(200, { data: [{ id: model.name }] });
  let j = {}; try { j = JSON.parse(b || '{}'); } catch { }
  const text = (j.messages || []).map((m) => typeof m.content === 'string' ? m.content : JSON.stringify(m.content)).join('\n'); model.calls++;
  const reply = (content) => send(200, { id: 'x', object: 'chat.completion', model: model.name, choices: [{ index: 0, message: { role: 'assistant', content }, finish_reason: 'stop' }] });
  if (replay) {
    if (isLinePrompt(text)) {                      // the recordings hold model readings, not line choices: those go to the live local Qwen gate
      if (liveUrl) { try { return await forward(req, b, res, rid); } catch (e) { return send(502, { error: String(e.message) }); } }
      unknown(text, j, rid); return send(500, { error: 'line choice: no live gate configured' }); }
    let k; try { k = await requestKey(j); } catch (e) { unknown(text, j, rid); return send(500, { error: e.message }); }
    const c = replay.get(k); if (c !== undefined) { credit(rid, 'replay'); return reply(c); } unknown(text, j, rid); return send(500, { error: 'not in the replay' }); }
  if (isLinePrompt(text)) { credit(rid, 'stub'); const ids = [...new Set([...text.matchAll(/\[(\d{1,3}\.\d{1,4})\]/g)].map((m) => m[1]))]; return reply(JSON.stringify({ lines: ids.slice(0, 6) })); }
  unknown(text, j, rid); send(500, { error: 'the stub answers only line choices' });                    // never an invented reading
}); });

// ── the browser ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
let pw, axeSrc, browser, ctx, p, MODEL_PORT;
const features = {}; const evidence = {};
let currentUrl = '';
const open = async (url) => { currentUrl = url;
  if (ctx) await ctx.close().catch(() => { });
  ctx = await browser.newContext({ viewport: { width: 1280, height: 900 }, colorScheme: 'light' }); p = await ctx.newPage();
  origin = new URL(url).origin;
  // only the current page counts, and nothing while the service is deliberately down (a page from before a restart still polls the old session)
  const pg = p, at = origin; const live = () => pg === p && !svcDown;
  // a refusal a row provokes on purpose (it declares the route) is recorded apart, never as a session error
  pg.on('console', (m) => { if (live() && m.type() === 'error') { const l = m.location() || {}; const msg = (m.text().slice(0, 200) + (l.url ? ` [${l.url.replace(at, '')}]` : '')).slice(0, 300);
    (l.url && rowCtx.expected.some((rx) => rx.test(l.url)) ? expectedErrors : consoleErrors).push(msg); } });
  pg.on('pageerror', (e) => { if (live()) consoleErrors.push('pageerror: ' + String(e).slice(0, 200)); });
  pg.on('response', (r) => { if (live() && r.status() >= 500 && r.url().startsWith(at)) failed.push(r.status() + ' ' + new URL(r.url()).pathname); });
  pg.on('requestfailed', (r) => { if (live() && r.url().startsWith(at) && !/aborted/i.test(r.failure()?.errorText || '')) failed.push('request failed ' + new URL(r.url()).pathname + ' ' + (r.failure()?.errorText || '')); });
  // errors count from the first load on (svcDown is cleared before the navigation); requests are watched only after it, because WebKit never
  // reports the document request of a page opened with a #fragment as finished
  svcDown = false; await p.goto(url); await p.waitForLoadState('networkidle'); watch(p); await settled(p, 'the first screen', { quietMs: 500 });
};
const api = (method, route, body) => p.evaluate(async ([m, r, b]) => { const x = await fetch(r, { method: m, headers: { 'content-type': 'application/json' }, body: b === undefined ? undefined : JSON.stringify(b) });
  let j = null; try { j = await x.json(); } catch { } return { status: x.status, json: j }; }, [method, route, body]);
const shot = async (label) => { const f = `${String(++shotN).padStart(3, '0')}-${label.replace(/[^A-Za-z0-9_.-]+/g, '_')}`; await p.screenshot({ path: path.join(SHOTS, f + '.png'), fullPage: true });
  const last = p.locator('aside[aria-label="Sidekick"] .msg.sk').last();
  if (await last.count()) { try { await last.scrollIntoViewIfNeeded(); await last.screenshot({ path: path.join(SHOTS, f + '-answer.png') }); } catch { } } return f + '.png'; };
const sk = () => p.locator('aside[aria-label="Sidekick"]');
// the last answer as the screen shows it: its text, and every current value it draws
const lastAnswer = async () => { const m = sk().locator('.msg.sk').last(); return { text: await m.innerText().catch(() => ''),
  values: await m.locator('[data-testid="current-value"] b').allInnerTexts().catch(() => []) }; };
const ensureSidekick = async () => { if (await p.getByLabel('Ask Sidekick').count()) return;
  await p.locator('a,button').filter({ hasText: /Sidekick/ }).first().click(); await p.getByLabel('Ask Sidekick').waitFor({ timeout: 15000 }); };
const ask = async (q) => { await ensureSidekick();
  const [resp] = await Promise.all([p.waitForResponse((r) => r.url().endsWith('/api/sidekick') && r.request().method() === 'POST', { timeout: 120000 }),
    (async () => { await p.getByLabel('Ask Sidekick').fill(q); await p.getByLabel('Ask Sidekick').press('Enter'); })()]);
  const json = await resp.json().catch(() => null); await settled(p, 'the Sidekick answer', { quietMs: 800, timeoutMs: 60000 });
  // every reply is kept as evidence (the screen shows what the reply says; the reply is what the rows judge)
  fs.mkdirSync(path.join(OUT, 'replies'), { recursive: true }); fs.writeFileSync(path.join(OUT, 'replies', `${String(++replyN).padStart(3, '0')}.json`), JSON.stringify({ question: q, reply: json }, null, 1));
  return json; };
let replyN = 0;
// axe (light and dark) and the 400 px check on whatever is on the screen now
const a11y = async (label) => { const out = [];
  for (const scheme of ['light', 'dark']) { await p.emulateMedia({ colorScheme: scheme }); await settled(p, scheme, { quietMs: 300 }); await p.evaluate(axeSrc);
    const r = await p.evaluate(async () => await window.axe.run(document, { runOnly: ['wcag2a', 'wcag2aa'] })); const bad = r.violations.filter((v) => ['serious', 'critical'].includes(v.impact));
    fs.writeFileSync(path.join(OUT, `axe-${label}-${scheme}.json`), JSON.stringify(r.violations, null, 1)); await shot(`${label}-${scheme}`);
    assert(!bad.length, `${label} ${scheme}: ` + bad.map((v) => v.id + ' x' + v.nodes.length).join(', ')); out.push(`${scheme} ${r.violations.length} minor`); }
  await p.emulateMedia({ colorScheme: 'light' }); await p.setViewportSize({ width: 400, height: 800 }); await settled(p, '400 px', { quietMs: 400 }); await shot(`${label}-400`);
  const w = await p.evaluate(() => ({ sw: document.documentElement.scrollWidth, vw: document.documentElement.clientWidth })); await p.setViewportSize({ width: 1280, height: 900 });
  assert(w.sw <= w.vw + 1, `${label}: scrolls sideways at 400 px (${w.sw} > ${w.vw})`); return out.join('; ') + `; 400 px ok`; };

// ── what each consumer says about each slot: {status, value, reasons} ──────────────────────────────────────────────────────────
const REASON_WORDS = { truncated: 'a length, count or work limit stopped the reading', timeout: 'a deadline stopped the reading', not_processed: 'a document was not analysed yet',
  unread_candidates: 'sentences that could change this were read by no rule', model_negative: "only a model's \"no change\" answer", unconfirmed: 'a model-proposed change waits for a person',
  model_unavailable: 'model-assisted reading was configured and gave no answer', model_not_used: 'model-assisted reading is not configured' };
const factsOf = (reply) => (reply && (reply.contract_facts || {}).facts) || null;
// the figures of the LAST answer only: earlier answers stay in the Sidekick transcript and must not be read as this one's
const uiView = async () => sk().locator('.msg.sk').last().locator('[data-testid="fact"]').evaluateAll((els) => els.map((e) => {
  const label = (e.querySelector('.fact-hd b') || {}).textContent || ''; const badge = e.querySelector('.fact-badge');
  const cur = e.querySelector('[data-testid="current-value"] b'); return { label: label.trim().toLowerCase(), status: badge && badge.dataset.status, value: cur ? cur.textContent.trim() : null,
    reasonsText: [...e.querySelectorAll('.fact-reasons li')].map((li) => li.textContent.trim()), name: e.getAttribute('aria-label') }; }));
const lineStatuses = (cites) => { const out = []; for (const c of cites || []) { const st = Object.fromEntries((c.line_status || []).map((x) => [x.line, (x.statuses || []).map((s) => s.status)]));
  if (c.added_by_app) { out.push([c.passage, st[''] || [], true]); continue; }
  const parts = String(c.passage || '').split(/\n[ \t]*\n/).filter((s) => s.trim() && s.trim() !== '[...]'); (c.lines || []).forEach((id, i) => out.push([parts[i] || '', st[id] || [], false])); } return out; };
// Line labels follow runtime-contracts' fact decision (aos.fact-decision/v1): an earlier value is labelled not_currently_applicable
// (history), a value of a withheld fact candidate. A line expected superseded / conditional / conflicted / unresolved is therefore met by
// that status or by its decision label; none of them is a current label. The fact's own status is checked separately.
const NOT_CURRENT = 'not_currently_applicable';
const lineLabelsFor = (st) => ({ superseded: ['superseded', NOT_CURRENT], conditional: ['conditional', 'candidate'], conflicted: ['conflicted', 'candidate'],
  unresolved: ['unresolved', 'candidate'] })[st] || [st];
// a folder whose answer is withheld as a whole before any figure is resolved (a file of it was not read): the reason is the one the
// fixture names, no figure carries a value, none of its figures is quoted, and the screen shows no current value
const wholeAnswerWithheld = async (f, r) => { const w = r.contract_facts_withheld || {}; const errs = [];
  if (w.reason !== f.unavailable) errs.push(`the answer is not withheld as ${f.unavailable}: ${JSON.stringify(w)}`); if (w.before_any_model_call !== true) errs.push('not withheld before any model call');
  for (const x of factsOf(r) || []) if (valueOf(x.value)) errs.push(`a figure with a value: ${JSON.stringify(x).slice(0, 120)}`);
  for (const n of f.never_quoted || []) if (JSON.stringify(r.citations || []).includes(n) || String(r.text || '').includes(n)) errs.push(`"${n}" is shown although the answer is withheld`);
  needUi(); for (const u of await uiView()) if (u.value) errs.push(`screen: current value "${u.value}"`);
  assert(!errs.length, errs.join('; ')); return `withheld as a whole: ${w.reason}`; };
const sameView = (a, b) => a && b && a.status === b.status && a.value === b.value && JSON.stringify(a.reasons) === JSON.stringify(b.reasons);

const fixturesBytes = fs.readFileSync(path.join(FIX, 'fixtures.json')); const FIXTURES_DIGEST = createHash('sha256').update(fixturesBytes).digest('hex');
if (FIXTURES_SHA && FIXTURES_SHA.toLowerCase() !== FIXTURES_DIGEST) { console.error(`fixtures.json is not the one generated in this run (${FIXTURES_DIGEST} vs ${FIXTURES_SHA})`); process.exit(2); }
const manifest = JSON.parse(fixturesBytes.toString('utf8'));
const fixtures = manifest.fixtures; const byId = Object.fromEntries(fixtures.map((f) => [f.id, f]));
const sourceIds = {};
const register = async (fid) => { const loc = svc.docsRoot() + svc.sep() + fid;
  const pr = await api('POST', '/api/sources/propose', { project_id: 'main', text: `use the files in "${loc}" as context` }); assert(pr.status === 200, 'propose ' + JSON.stringify(pr.json).slice(0, 200));
  const cf = await api('POST', '/api/sources/confirm', { project_id: 'main', confirmed_by: 'facts-acceptance', sources: [{ kind: 'files', location: loc }] }); assert(cf.status === 200, 'confirm ' + JSON.stringify(cf.json).slice(0, 300));
  const s = (cf.json || [])[0] || {}; sourceIds[fid] = s.source_id || s.id; assert(sourceIds[fid], 'no source id for ' + fid); return s.stats || {}; };
const unregister = async (fid) => { const r = await api('POST', '/api/sources/remove', { project_id: 'main', source_id: sourceIds[fid] }); if (r.status === 200) delete sourceIds[fid]; return r; };
// exactly these folders registered: retrieval and contract families never mix fixtures (they share wording on purpose)
const use = async (fids) => { for (const f of Object.keys(sourceIds)) if (!fids.includes(f)) { const r = await unregister(f); assert(r.status === 200, `remove ${f}: ${r.status}`); }
  for (const f of fids) if (!sourceIds[f]) await register(f); };
// anyway: save without the endpoint test (since 0.8.6 a save that fails the test is refused, 422 test_failed, unless save_anyway). Only the
// deliberately unreachable address of the "model unreachable" row is saved that way; a real endpoint must pass the test.
const authorizeModel = async (url, { anyway = false } = {}) => { const g = (await api('GET', '/api/model-egress')).json || {}; for (const a of g.authorizations || g.endpoints || []) await api('DELETE', '/api/model-egress/' + a.id);
  if (!url) return null; const r = await api('POST', '/api/model-egress', { url, categories: ['question', 'knowledge'], model: model.name, note: 'facts acceptance', ...(anyway ? { save_anyway: true } : {}) });
  assert(r.status === 200, 'model authorization: ' + JSON.stringify(r.json).slice(0, 200));
  // the line-choosing prompts come from agentic-os's own answer model (projects_api -> knowledge_model(): the person-authorized model egress
  // endpoint), not from Context Runtime: that path must reach nothing but this proxy, which forwards only to the approved endpoint
  const now = (await api('GET', '/api/model-egress')).json || {}; const auth = now.authorizations || now.endpoints || [];
  assert(auth.length === 1 && String(auth[0].url).replace(/\/$/, '') === url.replace(/\/$/, '') && now.serving === auth[0].id, 'the app\'s model egress is not only this proxy: ' + JSON.stringify(auth).slice(0, 200));
  return r.json.authorization; };
const modelOn = async () => { const mu = svc.modelUrl(MODEL_PORT); if (!mu) throw new Unsupported('no model endpoint reachable from the target machine'); await authorizeModel(mu); };
const modelOff = () => authorizeModel(null);
// A build without a model proposer (agentic_os.knowledge.facts.PROPOSER None, the release default: rules only) never offers a model's
// reading, whatever endpoint the person authorized. That is measured, not assumed: with an endpoint authorized, the unread figures of
// gen-unread still say model_not_used. The proposal and confirmation rows are then UNSUPPORTED with this reason (qualify_allowlist.json).
const NO_PROPOSER = 'release build has no model proposer; confirmation lifecycle covered by library/UI tests with a fake proposer';
let proposerAbsent = null;
const probeProposer = async () => { if (proposerAbsent !== null) return proposerAbsent; const f = byId['gen-unread']; await use([f.id]);
  await authorizeModel('http://127.0.0.1:9', { anyway: true }); const facts = factsOf(await ask(f.question)) || []; await modelOff();
  proposerAbsent = facts.length > 0 && facts.every((x) => reasonsOf(x).includes('model_not_used')); evidence.proposer = proposerAbsent ? 'absent (model_not_used with an endpoint authorized)' : 'present'; return proposerAbsent; };
const needProposals = async () => { if (MODEL_KIND === 'stub') throw new Unsupported('the stub never answers a reading prompt: run with AA_MODEL=replay (P5 recordings) or live');
  if (await probeProposer()) throw new Unsupported(NO_PROPOSER); };
const docAnswers = () => features.documentAnswers; const factUi = () => features.factUi; const confirmUi = () => features.confirm;
const needFacts = () => { if (!docAnswers()) absent('document answers carry no contract_facts in this build (P3a not merged)'); };
const needUi = () => { needFacts(); if (!factUi()) absent('Sidekick renders no contract-figure section in this build (P3b UI not pinned)'); };
const needConfirm = () => { needUi(); if (!confirmUi()) absent('/api/desktop does not offer fact_confirmation in this build (P3a confirmation endpoint not merged)'); };
const needExport = () => { if (!(features.desktop || {}).answer_export) absent('the build offers no export of document answers'); };
// The confirmation and export routes as the P3b screen calls them (redevops-projects src/data/factConfirmation.ts, its TODO(P3a) placeholder).
// When P3a publishes its routes, these lines follow it, together with that file.
// P3a's routes (agentic-os #1070): the card (GET, with can_decide), the decision (POST, human_only; 409 stale or already_decided), the records,
// the answer export (POST, behind answer_export) and, in a fault-injection TEST build only, the fault control.
const R_CARD = '/api/knowledge/fact-candidate', R_DECIDE = '/api/knowledge/fact-candidate/decision', R_RECORDS = '/api/knowledge/fact-confirmations',
  R_EXPORT = '/api/knowledge/answer-export', R_FAULTS = '/api/test/fact-faults';
const GATE_CODES = ['auth_required', 'csrf_invalid', 'agent_auth_required'];     // the local gate's refusals: before any route runs
const exportOf = async (q) => { const r = await api('POST', R_EXPORT, { project: 'main', question: q }); assert(r.status === 200 && r.json && r.json.schema === 'agentic-os.answer-export/v1', 'export: ' + r.status + ' ' + JSON.stringify(r.json).slice(0, 200)); return r.json; };
const RECORD_FIELDS = ['slot_ref', 'candidate_ref', 'decision', 'person', 'at', 'state', 'fact_ref', 'resolution_version', 'decided_at_resolution_version'];
const recordsFor = async (slot) => { const r = await api('GET', `${R_RECORDS}?project=main&slot=${encodeURIComponent(slot)}`);
  assert(r.status === 200 && r.json && Array.isArray(r.json.records), `records route: ${r.status} ${JSON.stringify(r.json).slice(0, 200)}`);
  for (const x of r.json.records) { for (const k of RECORD_FIELDS) assert(x && typeof x[k] === 'string' && x[k], `a record without ${k}: ${JSON.stringify(x).slice(0, 200)}`);
    assert(x.verifier_version === ROWS.verifier_version, `a record verified by ${x.verifier_version}, not ${ROWS.verifier_version}`); }
  return r.json.records; };
// open the review of the first model proposal on the screen; the card is the one the screen itself loaded
const openReview = async (fid) => { await use([fid]); await modelOn(); const r = await ask(byId[fid].question); needConfirm();
  const btn = sk().getByRole('button', { name: 'Review to confirm or reject' }); assert(await btn.count(), 'no proposal offered for review: ' + JSON.stringify(view(factsOf(r))).slice(0, 200));
  const [resp] = await Promise.all([p.waitForResponse((x) => x.url().includes(R_CARD + '?') && x.request().method() === 'GET', { timeout: 30000 }), btn.first().click()]);
  assert(resp.status() === 200, 'card route: ' + resp.status()); const u = new URL(resp.url()); const card = await resp.json();
  await sk().getByRole('button', { name: 'Confirm this proposal' }).waitFor({ timeout: 15000 });
  return { slot: u.searchParams.get('slot'), candidate: u.searchParams.get('candidate'), digest: card.digest, card, reply: r }; };
const decideClick = async (label) => { const [resp] = await Promise.all([p.waitForResponse((x) => x.url().endsWith(R_DECIDE) && x.request().method() === 'POST', { timeout: 30000 }),
  sk().getByRole('button', { name: label }).first().click()]); const j = await resp.json().catch(() => null); await settled(p, 'the decision', { quietMs: 800 }); return { status: resp.status(), json: j }; };
const cards = {};                                                   // slot -> card, for the restart and unauthorized checks
let agent = null;
const connectAgent = async (name) => { const a = await api('POST', '/api/local-agents', { name, grants: ['projects.read', 'sources.read', 'knowledge.read'], days: 1, client: 'generic' });
  assert(a.status === 200, 'connect: ' + JSON.stringify(a.json).slice(0, 200)); const id = a.json.agent_id || a.json.id || (a.json.agent || {}).id; const tok = a.json.token || svc.read(a.json.token_file).trim(); assert(id && tok, 'no agent id or token'); return { id, tok }; };
const search = async (tok, q) => bearer('/api/agent-gateway/capabilities/knowledge.search/invoke', tok, { query: q });
const outOf = (r) => (r.json && (r.json.output ?? r.json.result)) ?? null;
const passagesOf = (o) => Array.isArray(o) ? o : (o && Array.isArray(o.passages) ? o.passages : null);
const allow = async (ag, fids) => { const s = await api('PUT', `/api/local-agents/${ag.id}/sources`, { source_ids: fids.map((f) => sourceIds[f]) }); assert(s.status === 200, 'allow: ' + JSON.stringify(s.json).slice(0, 200)); };
const refusal = (r) => refusalCode(r.json);
const restart = async (extraEnv = {}) => { await svc.stop(); const u = await svc.start(extraEnv); await open(u); for (const k of Object.keys(sourceIds)) delete sourceIds[k]; return u; };

try {
  // ── setup (inside the try: a failure here is still written as a result) ─────────────────────────────────────────────────────────
  const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
  try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
  axeSrc = fs.readFileSync(require.resolve('axe-core/axe.min.js'), 'utf8');
  if (MODE === 'qualify' && MODEL_KIND === 'stub') throw new Error('qualify refuses the stub model: AA_MODEL=replay (with --model-replay) or AA_MODEL=live');
  if (MODE === 'qualify' && MODEL_KIND !== 'stub') assert(process.env.AA_MODEL_QWEN_ID, 'qualify needs AA_MODEL_QWEN_ID (the Qwen model id the run must use)');
  if (MODEL_KIND === 'live' || (MODEL_KIND === 'replay' && process.env.AA_MODEL_LIVE_URL)) liveUrl = process.env.AA_MODEL_LIVE_URL || '';
  if (liveUrl) {
    // exactly the approved endpoint (P5's approved-endpoint entry: the model itself, no gateway, no fallback), given as host:port in
    // AA_MODEL_LIVE_ENDPOINT (kept out of this repository); an IP literal, never a name; the shim ports that fall back to Grok are refused
    const u = new URL(liveUrl); const host = u.hostname.replace(/^\[|\]$/g, ''); const approved = process.env.AA_MODEL_LIVE_ENDPOINT || '';
    assert(approved, 'AA_MODEL_LIVE_ENDPOINT (host:port of the approved model endpoint) is not set');
    assert(u.protocol === 'http:' && !u.username && !u.password && (u.pathname === '/v1' || u.pathname === '/v1/' || u.pathname === '/'), 'live model: plain http to the endpoint\'s /v1, no credentials in the URL');
    assert(net.isIP(host), 'live model must be an IP literal, not a name: ' + u.hostname);
    assert(!['8010', '8011'].includes(u.port), `port ${u.port} falls back to Grok: refused`);
    assert(`${host}:${u.port}` === approved, `${host}:${u.port} is not the approved endpoint`); liveUrl = `http://${approved}`; evidence.live_endpoint = approved;
    const mr = await fetch(liveUrl.replace(/\/$/, '') + '/v1/models', { redirect: 'manual' }); assert(mr.status === 200, 'live /v1/models: ' + mr.status);
    const ids = ((await mr.json()).data || []).map((x) => String(x.id || ''));
    assert(ids.length && ids.every((i) => /qwen/i.test(i)) && !ids.some((i) => /grok/i.test(i)), 'live endpoint is not the local Qwen alone: ' + ids.join(', '));
    LIVE_QWEN = ids[0]; if (process.env.AA_MODEL_QWEN_ID) assert(LIVE_QWEN === process.env.AA_MODEL_QWEN_ID, `the live endpoint serves ${LIVE_QWEN}, not ${process.env.AA_MODEL_QWEN_ID}`); if (MODEL_KIND === 'live') model.name = LIVE_QWEN; evidence.live = { endpoint: approved, model: LIVE_QWEN };
  }
  if (MODEL_KIND === 'replay') {
    assert(REPLAY_DIR && fs.existsSync(path.join(REPLAY_DIR, 'index.json')), 'AA_MODEL=replay needs --model-replay <dir> with index.json');
    const idx = JSON.parse(fs.readFileSync(path.join(REPLAY_DIR, 'index.json'), 'utf8'));
    assert(idx.key_function === KEY_FUNCTION, `the replay must be keyed by P5's pinned function ${KEY_FUNCTION}, not ${idx.key_function}`);
    assert(typeof idx.model === 'string' && /qwen/i.test(idx.model) && !/grok/i.test(idx.model), 'the replay was not recorded from the Qwen model: ' + idx.model);
    if (LIVE_QWEN) assert(idx.model === LIVE_QWEN, `the replay's model ${idx.model} is not the live endpoint's ${LIVE_QWEN}`);
    if (process.env.AA_MODEL_QWEN_ID) assert(idx.model === process.env.AA_MODEL_QWEN_ID, `the replay's model is not ${process.env.AA_MODEL_QWEN_ID}`);
    assert(idx.source_run && typeof idx.source_run === 'string', 'the replay names no source run');
    const recs = idx.records || {}; const sha = (b) => createHash('sha256').update(b).digest('hex');
    assert(replayManifestDigest(idx, sha) === idx.manifest_sha256, 'the replay manifest digest does not cover its identity and records as written');
    const pinned = (process.env.AA_MODEL_REPLAY_MANIFEST || '').toLowerCase();
    if (MODE === 'qualify') { assert(/^[0-9a-f]{64}$/.test(pinned), 'qualify needs the replay manifest digest from P5\'s record (AA_MODEL_REPLAY_MANIFEST)');
      assert(/^[0-9a-f]{64}$/.test(ROWS.replay_manifest_sha256 || ''), 'no replay manifest digest committed in rows.json (replay_manifest_sha256)');
      assert(pinned === ROWS.replay_manifest_sha256, 'the replay manifest digest given to the run is not the committed one'); }
    if (pinned) assert(idx.manifest_sha256 === pinned, `the replay is not the recorded one: manifest ${idx.manifest_sha256} vs pinned ${pinned}`);
    replay = new Map();
    for (const f of ['model_root', 'artifact_digest', 'model_revision']) assert(typeof idx[f] === 'string' && idx[f], `the replay index names no ${f} (part of P5's key)`);
    for (const [k, r] of Object.entries(recs)) { assert(r && /^[A-Za-z0-9._-]+$/.test(r.file || ''), 'a record file name that is not plain: ' + JSON.stringify(r));
      assert(/^[0-9a-f]{64}$/.test(r.document_sha || ''), 'a record without the document_sha it was recorded from: ' + JSON.stringify(r));
      const buf = fs.readFileSync(path.join(REPLAY_DIR, r.file)); assert(sha(buf) === r.sha256, `record ${r.file} does not match its digest`); replay.set(k, JSON.parse(buf.toString('utf8')).content); }
    // an empty replay only from a build that sends Context Runtime no reading request (no model proposer) and says so; any reading request
    // the run then receives has no record, is refused and listed (model-prompts-unrecognised.json), and qualify fails
    assert(replay.size || idx.no_reading_requests === true, 'empty replay'); model.name = idx.model; await startKeyHelper(path.join(REPLAY_DIR, 'index.json'));
    evidence.replay = { model: idx.model, records: replay.size, source_run: idx.source_run, manifest_sha256: idx.manifest_sha256, key_function: KEY_FUNCTION };
  }
  await new Promise((r) => modelSrv.listen(0, process.env.AA_MODEL_BIND || '127.0.0.1', r)); MODEL_PORT = modelSrv.address().port;
  browser = await pw[BROWSER].launch();
  if (local) fs.mkdirSync(path.join(home, 'contracts'), { recursive: true });

  // ── M: install, launch, drive, screenshot ──────────────────────────────────────────────────────────────────────────────────────
  let url;
  await check('M-01', 'mechanics', 'the installed service starts in a throwaway profile and prints its one-time sign-in link', async () => { url = await svc.start(); return redact(url); });
  if (!url) throw new Error('the service did not start; nothing after this can be judged');
  await check('M-02', 'mechanics', 'the browser signs in with the link and the app answers /api/desktop', async () => { await open(url);
    const f = await api('GET', '/api/desktop'); assert(f.status === 200 && f.json && typeof f.json === 'object', 'GET /api/desktop: ' + f.status); await describeBuild('production', SIDECAR); features.desktop = f.json; features.confirm = f.json.fact_confirmation === true; return JSON.stringify(f.json); });
  await check('M-03', 'mechanics', 'every fixture folder (generated, public, pack) is pushed to the target and registered through the product routes', async () => {
    svc.push(path.join(FIX, 'folders')); const st = {}; for (const f of fixtures) st[f.id] = await register(f.id); evidence.registration = st;
    const ls = (await api('GET', '/api/projects/main/sources')).json || []; assert(ls.length >= fixtures.length, `listed ${ls.length} of ${fixtures.length}`); return `${fixtures.length} folders registered`; });
  const first = byId['gen-family'];
  await check('M-04', 'mechanics', 'Sidekick answers a question through the real box with the folder\'s passages (no model)', async () => { await use([first.id]); const r0 = await ask(first.question);
    assert(r0 && Array.isArray(r0.citations) && r0.citations.length, 'no citations: ' + JSON.stringify(r0).slice(0, 300)); assert(JSON.stringify(r0.citations).includes('USD'), 'the folder\'s figures are not quoted');
    features.documentAnswers = !!r0.contract_facts; if (features.documentAnswers) assert(r0.resolution && r0.verdict && !('resolved_context' in r0), 'a document answer without resolution and verdict: ' + Object.keys(r0).join(','));
    if (features.documentAnswers) { const vs = [...new Set((r0.contract_facts.facts || []).map((f) => f.verifier_version))]; evidence.verifier_version = vs;
      assert(vs.length === 1 && vs[0] === ROWS.verifier_version, `the facts were verified by ${vs.join(', ')}, not ${ROWS.verifier_version}`); } features.factUi = (await sk().locator('[data-testid="fact"]').count()) > 0; evidence.first_reply_keys = Object.keys(r0);
    return `citations ${r0.citations.length}; contract_facts ${features.documentAnswers}; fact section ${features.factUi}`; });
  for (const [label, o] of [['light-1280', { scheme: 'light', w: 1280 }], ['dark-1280', { scheme: 'dark', w: 1280 }], ['light-400', { scheme: 'light', w: 400 }]]) {
    await check('M-05-' + label, 'mechanics', `a screenshot of the answer in ${label}`, async () => { await p.emulateMedia({ colorScheme: o.scheme }); await p.setViewportSize({ width: o.w, height: 900 });
      await settled(p, 'the new layout', { quietMs: 400 }); const f = await shot('answer-' + label); await p.setViewportSize({ width: 1280, height: 900 }); await p.emulateMedia({ colorScheme: 'light' });
      assert(fs.statSync(path.join(SHOTS, f)).size > 5000, 'an empty screenshot'); return f; });
  }
  await check('M-06', 'accessibility', 'axe (WCAG 2 A/AA) finds no serious or critical violation with an answer shown, light and dark, and 400 px does not scroll sideways', async () => a11y('answer'));
  await check('M-07', 'accessibility', 'the accessibility tree of the Sidekick panel is recorded (the tree assistive technology reads)', async () => {
    const t = typeof sk().ariaSnapshot === 'function' ? await sk().ariaSnapshot() : JSON.stringify(await p.accessibility.snapshot({ root: await sk().elementHandle() }), null, 1);
    fs.writeFileSync(path.join(OUT, 'aria-sidekick-answer.txt'), t); assert(t && t.length > 20 && /USD/.test(t), 'the tree has no answer in it'); return `${t.split('\n').length} lines`; });
  await check('M-08', 'narrow', 'at 400 px the page with an answer does not scroll sideways', async () => { await p.setViewportSize({ width: 400, height: 800 }); await settled(p, '400 px', { quietMs: 400 });
    const r = await p.evaluate(() => ({ sw: document.documentElement.scrollWidth, vw: document.documentElement.clientWidth })); await p.setViewportSize({ width: 1280, height: 900 });
    assert(r.sw <= r.vw + 1, `scrolls sideways: ${r.sw} > ${r.vw}`); return `${r.sw} <= ${r.vw}`; });

  // ── S: every fact status, through the screen and the reply ────────────────────────────────────────────────────────────────────
  const replies = {};
  for (const f of fixtures.filter((x) => x.kind === 'generated' && Object.keys(x.slots).length && !x.with)) {
    await check('S-' + f.id, 'status', `${f.id}: ${f.purpose}`, async () => {
      await use([f.id]); await modelOff(); const r = await ask(f.question); replies[f.id] = r; await shot('status-' + f.id);
      assert(r && Array.isArray(r.citations), 'no reply'); needFacts(); const v = view(factsOf(r)); const errs = [];
      if (f.unavailable) return await wholeAnswerWithheld(f, r);
      for (const [slot, exp] of Object.entries(f.slots)) { const got = v[slot]; if (!got) { errs.push(`${slot}: missing`); continue; }
        if (!exp.withheld && got.status !== exp.status) errs.push(`${slot}: status ${got.status} != ${exp.status}`); if ((exp.value ?? null) !== (got.value ?? null)) errs.push(`${slot}: value ${got.value} != ${exp.value}`); }
      const ls = lineStatuses(r.citations); for (const [needle, st] of f.lines || []) { const hit = ls.find(([t]) => t.includes(needle));
        if (!hit) errs.push(`line "${needle}" is not quoted`); else if (!lineLabelsFor(st).some((x) => hit[1].includes(x))) errs.push(`line "${needle}": ${hit[1]} lacks ${st}`); }
      for (const n of f.never_quoted || []) if (JSON.stringify(r.citations).includes(n)) errs.push(`"${n}" is quoted although the figure is withheld`);
      assert(!errs.length, errs.join('; '));
      needUi(); const ui = await uiView(); for (const [slot, exp] of Object.entries(f.slots)) { const u = ui.find((x) => x.label === slot);
        if (!u) { errs.push(`screen: no section for ${slot}`); continue; } if (!exp.withheld && u.status !== exp.status) errs.push(`screen ${slot}: ${u.status}`);
        if (['in_force', 'deleted'].includes(exp.status) ? u.value !== exp.value : !!u.value) errs.push(`screen ${slot}: current value "${u.value}" for ${exp.status || 'withheld'}`);
        if (!u.name || !u.name.includes(':')) errs.push(`screen ${slot}: no accessible name with the status`); }
      assert(!errs.length, errs.join('; ')); return Object.entries(f.slots).map(([s, e]) => `${s}=${e.withheld ? 'withheld' : e.status}`).join(', ');
    });
  }
  await check('S-all', 'status', 'every status of the contract is produced by some fixture (superseded at least as a line status)', async () => { needFacts();
    const seen = new Set(); for (const r of Object.values(replies)) { for (const f of factsOf(r) || []) seen.add(f.status); for (const [, st] of lineStatuses(r.citations)) st.forEach((s) => { seen.add(s); if (s === NOT_CURRENT) seen.add('superseded'); }); }
    const miss = manifest.statuses.filter((s) => !seen.has(s)); assert(!miss.length, 'not produced: ' + miss.join(', ')); return [...seen].sort().join(', '); });
  // Public and pack cases: each answer case records one outcome - correct (the expected figure in force), wrong (another figure of the same
  // unit in force) or withheld; each abstain case: abstained (nothing current) or wrong. A case row fails only on wrong. The gate is P-aggregate:
  // per dataset, zero wrong and the correct count at least the D-A4 baseline (no regression). Blanket withholding never passes.
  const caseOutcomes = {};
  for (const f of fixtures.filter((x) => x.kind !== 'generated')) await check('P-' + f.id, 'status', `${f.id} (${f.kind}, ${f.expect_kind}): its outcome is correct or withheld, never wrong`, async () => {
    await use([f.id]); await modelOff(); const r = await ask(f.question); await shot('public-' + f.id); assert(r && Array.isArray(r.citations), 'no reply');
    needFacts(); const v = view(factsOf(r)); assert(Object.keys(v).length, 'no contract figure in the reply');
    const { outcome, current, matchedWrong, crossSlot, strict, slots } = outcomeOf(f, viewWithTerms(factsOf(r)));
    caseOutcomes[f.id] = { kind: f.expect_kind, outcome, current: current.map(([k, x]) => `${k}=${x.value}`), matched_wrong_figures: matchedWrong, cross_slot_figures: crossSlot, slots, strict_fallback: strict, hints_from: f.slot_hints_from || null };
    assert(outcome !== 'wrong', `wrong: ${JSON.stringify(current)} (expected ${f.figures.map((g) => g.value).join(', ') || 'nothing current'})`); return outcome; });
  await check('P-aggregate', 'status', 'every dataset the D-A4 baseline names is measured: zero wrong, abstain cases show nothing current, and the correct count at least its baseline (no regression)', async () => {
    needFacts(); const cases = fixtures.filter((x) => x.kind !== 'generated'); assert(Object.keys(caseOutcomes).length === cases.length, 'not every case recorded an outcome');
    const per = new Map(); for (const f of cases) { const ds = f.dataset || f.kind; if (!per.has(ds)) per.set(ds, { correct: 0, wrong: 0, withheld: 0, abstained: 0 }); per.get(ds)[caseOutcomes[f.id].outcome]++; }
    const n = (k) => [...per.values()].reduce((a, d) => a + d[k], 0);
    evidence.case_outcomes = { correct: n('correct'), wrong: n('wrong'), withheld: n('withheld'), abstained: n('abstained'), per_dataset: Object.fromEntries(per), cases: caseOutcomes,
      strict_fallback_cases: Object.entries(caseOutcomes).filter(([, o]) => o.strict_fallback).map(([id]) => id) };
    const file = process.env.AA_DA4_BASELINE || '', pin = (process.env.AA_DA4_BASELINE_SHA256 || '').toLowerCase();
    const bytes = file && fs.existsSync(file) ? fs.readFileSync(file) : null;
    const errs = coverageErrors(per, bytes, pin, (b) => createHash('sha256').update(b).digest('hex'), ROWS.da4_baseline_sha256);
    let base = { datasets: {} }; if (!errs.length) base = JSON.parse(bytes.toString('utf8'));
    const missing = Object.keys(base.datasets || {}).filter((ds) => !(manifest.datasets || []).includes(ds)); if (missing.length) errs.push('fixtures built without the baseline datasets: ' + missing.join(','));
    evidence.da4_baseline = { file: file ? path.basename(file) : null, sha256: pin || null, committed: ROWS.da4_baseline_sha256 || null, heads: base.heads || base.head_shas || null };
    assert(n('wrong') === 0 && !errs.length, [n('wrong') ? `${n('wrong')} wrong` : '', ...errs].filter(Boolean).join('; '));
    return [...per].map(([ds, d]) => `${ds} ${d.correct}/${base.datasets[ds].correct}`).join(', ') + '; wrong 0'; });

  // ── R: every incomplete-analysis reason ───────────────────────────────────────────────────────────────────────────────────────
  const reasonRow = async (f, mm, reasons) => {
    await use([f.id]); if (mm === 'none') await modelOff(); else if (mm === 'unreachable') await authorizeModel('http://127.0.0.1:9', { anyway: true }); else { await modelOn(); }
    const r = await ask(f.question); await shot(`reason-${f.id}-${mm}`); needFacts(); if (mm !== 'none') await needProposals();
    const v = view(factsOf(r)); const errs = []; for (const slot of Object.keys(f.slots)) { const got = v[slot]; if (!got) { errs.push(slot + ' missing'); continue; }
      if (got.value) errs.push(`${slot} shows ${got.value}`); for (const rs of reasons) if (!got.reasons.includes(rs)) errs.push(`${slot} lacks ${rs} (has ${got.reasons})`); }
    assert(!errs.length, errs.join('; ')); needUi(); const ui = await uiView(); for (const rs of reasons) if (!ui.some((u) => u.reasonsText.some((t) => t.includes(REASON_WORDS[rs].slice(0, 30))))) errs.push(`no words for ${rs}`);
    assert(!errs.length, errs.join('; ')); await modelOff(); return reasons.join(', '); };
  for (const f of fixtures.filter((x) => x.reasons_by_model)) for (const [mm, reasons] of Object.entries(f.reasons_by_model))
    await check(`R-${f.id}-${mm}`, 'reason', `${f.id}, model ${mm}: the figures are withheld with ${reasons.join(' + ')}, in the reply and in words on the screen`, () => reasonRow(f, mm, reasons));
  await check('R-truncated', 'reason', 'a document over the extraction limit: the folder\'s answer is withheld as a whole (not_indexed), never an older value', async () => {
    // a FILE over the extraction size limit is not read at all: the folder's answer is withheld as a whole (not_indexed, "a registered folder
    // has not been read completely"), never an older value. Context Runtime's own "truncated" (a bound cut its reading of a document) is the
    // analysis reason of a document that was read; no fixture produces it from the outside.
    const f = byId['gen-truncated']; await use([f.id]); await modelOff(); const r = await ask(f.question); await shot('reason-truncated'); needFacts();
    // the screen shows the answer withheld with no current value (wholeAnswerWithheld); Projects UI v0.5.8 words a whole-answer withhold it
    // has no phrase for as "its record is malformed" (backlog 2026-12-08), so the reason is checked in the reply, where it is not_indexed
    return await wholeAnswerWithheld(f, r); });

  // ── V: provenance (model proposal, app-added clause) ────────────────────────────────────────────────────────────────────────
  await check('V-added', 'provenance', 'a clause the app added beside a chosen superseded line is marked "added by the app" in the reply and on the screen', async () => {
    await use([first.id]); await modelOn(); const r = await ask(first.question); await shot('provenance-added'); await modelOff();
    assert(r.model_selected === true, `the model path was not used (model calls ${model.calls}; withheld: ${JSON.stringify(r.model_answer_withheld ?? null).slice(0, 200)})`); needFacts();
    const added = (r.citations || []).filter((c) => c.added_by_app); assert(added.length, 'no added_by_app citation');
    assert(JSON.stringify(added.map((c) => c.locator).sort()) === JSON.stringify([...(r.contract_facts.added_locators || [])].sort()), 'added citations and added_locators disagree'); needUi();
    assert(await sk().getByText(/Added by the app/).count(), 'no "Added by the app" mark on the screen'); return added.map((c) => c.locator).join(', '); });
  await check('V-proposal', 'provenance', 'a model\'s proposal is listed labelled (model id and version, not confirmed), never as the current value; the list passes axe and 400 px', async () => {
    const f = byId['gen-unread']; await use([f.id]); await modelOn(); const r = await ask(f.question); await shot('provenance-proposal'); needFacts(); await needProposals();
    const props = proposalsOf(factsOf(r));
    assert(props.length, 'no model-proposed candidate in the reply'); for (const c of props) assert((c.extractor || {}).id && (c.extractor || {}).version, 'a proposal without its model id and version: ' + JSON.stringify(c).slice(0, 200));
    needUi(); assert(await sk().locator('[data-testid="fact-candidate"]').filter({ hasText: "Model's proposal, not confirmed" }).count(), 'no labelled proposal');
    for (const u of await uiView()) assert(!u.value, `a current value "${u.value}" while only a proposal exists`); const a = await a11y('proposal-list'); await modelOff(); return `${props.length} proposal(s); ${a}`; });

  // ── C: review, unauthorized, stale, confirm, reject, concurrent, guard, invalidation ───────────────────────────────────────────
  let cardA = null;
  await check('C-review', 'confirmation', 'Review shows the sentence, document, value, model and verifier before any decision; the dialog passes axe and 400 px', async () => {
    needConfirm(); await needProposals(); cardA = await openReview('gen-unread'); const c = cardA.card; cards[cardA.slot] = cardA;
    for (const k of ['sentence', 'file', 'value', 'digest', 'fact_ref', 'resolution_version', 'as_of', 'snapshot_id']) assert(c[k], `the card has no ${k}`);
    assert((c.model || {}).id && (c.model || {}).version && (c.item || {}).verification, 'the card names no model or verification state');
    // the card is bound to the answer it came from: named by as_of + snapshot_id or fact_ref + resolution_version, neither is refused (422)
    const q = (o) => `${R_CARD}?${new URLSearchParams({ project: 'main', slot: cardA.slot, candidate: cardA.candidate, ...o })}`; rowCtx.expected.push(/fact-candidate\?/);
    const byAnswer = await api('GET', q({ as_of: c.as_of, snapshot_id: c.snapshot_id })), byFact = await api('GET', q({ fact_ref: c.fact_ref, resolution_version: c.resolution_version }));
    assert(byAnswer.status === 200 && byAnswer.json.digest === c.digest && byFact.status === 200 && byFact.json.digest === c.digest, `the card by its answer: ${byAnswer.status}/${byFact.status}`);
    const none = await api('GET', q({})); assert(none.status === 422, 'a card without its answer named: ' + none.status);
    const other = await api('GET', q({ fact_ref: c.fact_ref, resolution_version: '0'.repeat(64) })); assert(other.status === 409 && refusal(other) === 'stale', 'a card for another resolution: ' + other.status);
    const g = await sk().locator('.fact-review').innerText(); for (const t of [c.sentence, c.file, c.value, c.model.id]) assert(g.includes(t), `the review does not show "${t}"`);
    return await a11y('review'); });
  // What a refused request is aimed at: the reviewed card when there is one; otherwise (a build that never offers a proposal) a decision
  // fabricated for a real figure of gen-unread: its slot, fact and resolution, with a candidate and a digest no card ever had. Either way the
  // request must be refused and nothing recorded for that slot.
  let target = null;
  const targetOf = async () => { if (cardA) return { slot: cardA.slot, body: decisionBody(cardA, 'confirm') }; if (target) return target;
    const f = byId['gen-unread']; await use([f.id]); await modelOff(); const r = await ask(f.question); const fact = (factsOf(r) || []).find((x) => x.slot_ref && x.fact_ref);
    assert(fact, 'no figure to aim a decision at'); target = { slot: fact.slot_ref, fact, as_of: (r.contract_facts || {}).as_of || null,
      body: { project: 'main', slot: fact.slot_ref, candidate: fact.slot_ref + '@fabricated', decision: 'confirm', digest: '0'.repeat(64),
        fact_ref: fact.fact_ref, resolution_version: fact.resolution_version, as_of: (r.contract_facts || {}).as_of } }; return target; };
  const noDecision = async (fn) => { const t = await targetOf(); const before = await recordsFor(t.slot); const r = await fn(t); const after = await recordsFor(t.slot);
    assert(JSON.stringify(after) === JSON.stringify(before), 'a decision was recorded: ' + JSON.stringify(after).slice(0, 200)); return r; };
  // What each of these proves, and no more: anonymous and wrong-CSRF requests are stopped by the local gate before the route runs; an agent's
  // bearer is stopped there too (it admits only the agent-gateway paths), so that row is the same check as anonymous, plus the fact that the
  // gateway offers the agent no capability that decides a figure. The route's own refusal of another person is a hosted check (see below).
  await check('C-unauthorized-anonymous', 'confirmation', 'a request without the person\'s session is refused by the gate (auth_required) and records nothing', async () => { needConfirm();
    const r = await noDecision((t) => raw(R_DECIDE, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(t.body) }));
    assert(r.status === 401 && refusal(r) === 'auth_required', `status ${r.status} ${JSON.stringify(r.json)}`);
    const card = await raw(`${R_CARD}?${new URLSearchParams({ project: 'main', slot: (await targetOf()).slot, candidate: 'x' })}`); assert(card.status === 401 && refusal(card) === 'auth_required', `card route: ${card.status}`);
    return `${r.status} ${refusal(r)}${cardA ? '' : ' (no proposal in this build: a fabricated decision)'}`; });
  await check('C-unauthorized-csrf', 'confirmation', 'the person\'s session with a wrong CSRF token is refused by the gate (csrf_invalid) and records nothing', async () => { needConfirm();
    const tok = await p.evaluate(() => sessionStorage.getItem('agentic_os.session')); assert(tok, 'no session token in the page');
    const r = await noDecision((t) => raw(R_DECIDE, { method: 'POST', headers: { 'content-type': 'application/json', 'x-agentic-session': tok, 'x-agentic-csrf': 'not-the-token', origin }, body: JSON.stringify(t.body) }));
    assert(r.status === 403 && refusal(r) === 'csrf_invalid', `status ${r.status} ${JSON.stringify(r.json)}`); return `${r.status} ${refusal(r)}`; });
  await check('C-unauthorized-agent', 'confirmation', 'a connected agent cannot decide: its bearer is stopped by the gate (the same check as anonymous) and the gateway offers it no capability that decides a figure', async () => {
    needConfirm(); agent = agent || await connectAgent('facts agent');
    const r = await noDecision((t) => bearer(R_DECIDE, agent.tok, t.body)); assert([401, 403].includes(r.status) && GATE_CODES.includes(refusal(r)), `status ${r.status} ${JSON.stringify(r.json)}`);
    const caps = await raw('/api/agent-gateway/capabilities', { headers: { authorization: 'Bearer ' + agent.tok } }); assert(caps.status === 200, 'the gateway capability list: ' + caps.status);
    const names = JSON.stringify(caps.json); assert(!/fact.?confirm|fact.?candidate|confirm_fact/i.test(names), 'the gateway offers a figure decision: ' + names.slice(0, 200));
    return `${r.status} ${refusal(r)} at the gate; no deciding capability`; });
  await check('C-unauthorized-person', 'confirmation', 'a signed-in person who is not the owner cannot decide (the route\'s own refusal)', async () => { needConfirm();
    throw new Unsupported('desktop has a single person (local-owner); hosted-only check'); });
  await check('C-stale', 'confirmation', 'a decision on a card whose document changed is refused as stale (409, code "stale") and the screen says to look again', async () => {
    needConfirm(); await needProposals(); rowCtx.expected.push(/fact-candidate\/decision$/); const f = byId['gen-unread-stale']; const c = await openReview(f.id); const file = 'A1_Side_Letter.txt';
    svc.write(`${f.id}${svc.sep()}${file}`, fs.readFileSync(path.join(FIX, 'folders', f.id, file), 'utf8').replace('USD 15,000', 'USD 15,200')); await register(f.id);
    const d = await decideClick('Confirm this proposal'); assert(d.status !== 404, 'the decision route is missing');
    assert(d.status === 409 && refusal(d) === 'stale', `expected 409 stale, got ${d.status} ${JSON.stringify(d.json).slice(0, 200)}`);
    assert(await sk().getByText(/changed since you looked/i).count(), 'the screen does not say to look again'); await shot('stale');
    const recs = await recordsFor(c.slot); assert(!recs.some((x) => x.candidate_ref === c.candidate && x.decision === 'confirm' && x.state === 'active'), 'the stale decision was recorded'); return '409 stale'; });
  await check('C-confirm', 'confirmation', 'Confirm records the person\'s decision (a well-formed record); asking again shows "Confirmed by" and the checks still apply', async () => {
    needConfirm(); await needProposals(); const c = await openReview('gen-unread'); cards[c.slot] = c; const d = await decideClick('Confirm this proposal');
    assert(d.status === 200 && d.json && d.json.record, `decision: ${d.status} ${JSON.stringify(d.json).slice(0, 200)}`);
    const recs = await recordsFor(c.slot); assert(recs.some((x) => x.candidate_ref === c.candidate && x.decision === 'confirm' && x.state === 'active'), 'no active confirm record: ' + JSON.stringify(recs));
    const r = await ask(byId['gen-unread'].question); await shot('confirmed'); assert(await sk().getByText(/Confirmed by/).count(), 'no "Confirmed by" after confirming');
    evidence.confirmed = view(factsOf(r)); const label = String(c.card.slot || '').toLowerCase(); const x = evidence.confirmed[label];
    assert(x && x.status === 'in_force' && x.value && String(x.value).replace(/[,\s]/g, '') === String(c.card.value).replace(/[,\s]/g, ''),
      `after confirming ${c.card.value} for ${label} (nothing else open in this family) it is not the value in force: ${JSON.stringify(x)}`);
    const u = (await uiView()).find((y) => y.label === label); assert(u && u.status === 'in_force' && u.value, 'the screen does not show it in force: ' + JSON.stringify(u)); return JSON.stringify(x); });
  await check('C-reject', 'confirmation', 'Reject is recorded and leaves the figure without a current value: neither the original nor the proposal is made current', async () => {
    needConfirm(); await needProposals(); const btn = sk().getByRole('button', { name: 'Review to confirm or reject' }); assert(await btn.count(), 'no second proposal to reject');
    const [resp] = await Promise.all([p.waitForResponse((x) => x.url().includes(R_CARD + '?'), { timeout: 30000 }), btn.first().click()]); const u = new URL(resp.url()); const card = await resp.json();
    const slot = u.searchParams.get('slot'), cand = u.searchParams.get('candidate'); cards[slot] = { slot, candidate: cand, digest: card.digest, card };
    const d = await decideClick('Reject this proposal'); assert(d.status === 200, `reject: ${d.status}`);
    const recs = await recordsFor(slot); assert(recs.some((x) => x.candidate_ref === cand && x.decision === 'reject'), 'no reject record');
    const r = await ask(byId['gen-unread'].question); await shot('rejected'); const label = String(card.slot || '').toLowerCase(); const x = view(factsOf(r))[label];
    assert(x && x.status !== 'in_force' && !x.value, `after reject ${label}: ${JSON.stringify(x)}`); return JSON.stringify(x); });
  await check('C-concurrent', 'confirmation', 'decisions raced in parallel pairs (one barrier): exactly one winner per proposal, the loser already_decided (stale only if the resolution changed)', async () => {
    needConfirm(); await needProposals(); rowCtx.expected.push(/fact-candidate\/decision$/, /fact-candidate\?/); const f = byId['gen-unread-race'];
    const first = await openReview(f.id); const facts = factsOf(first.reply) || []; const pairs = [];
    for (const fact of facts) for (const pr of (fact.confirmation || {}).proposed || []) {
      const q = new URLSearchParams({ project: 'main', slot: fact.slot_ref, candidate: pr.ref, fact_ref: fact.fact_ref, resolution_version: fact.resolution_version });
      const card = await api('GET', `${R_CARD}?${q}`); assert(card.status === 200, 'card ' + card.status); pairs.push({ slot: fact.slot_ref, candidate: pr.ref, card: card.json, label: String(fact.slot).toLowerCase() }); }
    const slots = new Set(pairs.map((x) => x.label)); for (const want of f.race_slots) assert(slots.has(want), `no proposal for ${want}: the race fixture does not exercise it`);
    // the barrier: every request of every pair is built first and started in one turn of the page's event loop
    const bodies = pairs.flatMap((c) => ['confirm', 'reject'].map((d) => decisionBody(c, d)));
    const outs = await p.evaluate(async ([route, bs]) => { const go = bs.map((b) => () => fetch(route, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(b) }));
      const rs = await Promise.all(go.map((g) => g())); return Promise.all(rs.map(async (r) => ({ status: r.status, json: await r.json().catch(() => null) }))); }, [R_DECIDE, bodies]);
    const errs = [];
    for (let k = 0; k < pairs.length; k++) { const [a, b] = [outs[2 * k], outs[2 * k + 1]]; const won = [a, b].filter((x) => x.status === 200), lost = [a, b].filter((x) => x.status !== 200);
      if (won.length !== 1 || lost.length !== 1 || lost[0].status !== 409) { errs.push(`${pairs[k].label}: ${a.status}/${b.status}`); continue; }
      const recs = (await recordsFor(pairs[k].slot)).filter((x) => x.candidate_ref === pairs[k].candidate); if (recs.length !== 1) errs.push(`${pairs[k].label}: ${recs.length} records`);
      const code = refusal(lost[0]); const changed = recs[0] && recs[0].resolution_version !== recs[0].decided_at_resolution_version;
      if (!(code === 'already_decided' || (code === 'stale' && changed))) errs.push(`${pairs[k].label}: the loser got ${code}${code === 'stale' ? ' without a changed resolution' : ''}`); }
    await modelOff(); assert(!errs.length, errs.join('; ')); return `${pairs.length} pairs, one winner each`; });
  await check('C-guard', 'confirmation', 'confirming every proposal never makes a conflicted, unresolved or incompletely read figure current', async () => {
    needConfirm(); if (MODEL_KIND !== 'stub' && await probeProposer()) return await guardWithoutProposals(); await needProposals(); const f = byId['gen-guard']; await use([f.id]); await modelOn(); const pre = view(factsOf(await ask(f.question)));
    for (const [slot, kinds] of Object.entries(f.guarded)) assert(pre[slot] && kinds.includes(pre[slot].status), `${slot} is ${pre[slot] && pre[slot].status} before any confirmation, not one of ${kinds}: the fixture does not exercise the guard`);
    const confirmedSlots = new Map(); let n = 0;
    for (; n < 8; n++) { const btn = sk().getByRole('button', { name: 'Review to confirm or reject' }); if (!(await btn.count())) break;
      const [cr] = await Promise.all([p.waitForResponse((x) => x.url().includes(R_CARD + '?') && x.request().method() === 'GET', { timeout: 30000 }), btn.first().click()]); const card = await cr.json();
      await sk().getByRole('button', { name: 'Confirm this proposal' }).waitFor({ timeout: 15000 }); const d = await decideClick('Confirm this proposal'); assert(d.status === 200, 'confirm ' + d.status);
      const label = String(card.slot || '').toLowerCase(); confirmedSlots.set(label, (confirmedSlots.get(label) || 0) + 1); }
    // every guarded slot: confirmed at least once, or the app declined explicitly (its card says it may not be decided, with the reason)
    const unconfirmed = Object.keys(f.guarded).filter((sl) => !confirmedSlots.has(sl)); const declined = {};
    for (const sl of unconfirmed) { const fact = (factsOf(await ask(f.question)) || []).find((x) => String(x.slot).toLowerCase() === sl);
      const pr = fact && ((fact.confirmation || {}).proposed || [])[0]; if (!pr) continue;
      const q = new URLSearchParams({ project: 'main', slot: fact.slot_ref, candidate: pr.ref, fact_ref: fact.fact_ref, resolution_version: fact.resolution_version });
      rowCtx.expected.push(/fact-candidate\?/); const card = await api('GET', `${R_CARD}?${q}`);
      // a decline is only what the app says it is: can_decide false, or a refusal code named in rows.json (guard_decline_codes)
      if ((card.status === 200 && card.json.can_decide === false) || (card.status >= 400 && (ROWS.guard_decline_codes || []).includes(refusal(card)))) declined[sl] = card.status === 200 ? 'can_decide false' : refusal(card); }
    const notExercised = unconfirmed.filter((sl) => !declined[sl]); assert(!notExercised.length, `no confirmation and no explicit decline for: ${notExercised.join(', ')}`);
    evidence.guard = { confirmed: Object.fromEntries(confirmedSlots), declined }; const post = view(factsOf(await ask(f.question))); await shot('guard'); const errs = [];
    for (const [slot, kinds] of Object.entries(f.guarded)) { const a = pre[slot], b = post[slot]; if (!a || !b) { errs.push(`${slot} missing`); continue; }
      if (kinds.includes(a.status) && (b.status === 'in_force' || b.value)) errs.push(`${slot}: ${a.status} became ${b.status} ${b.value}`); }
    await modelOff(); assert(!errs.length, errs.join('; ')); return `${n} confirmed; ` + JSON.stringify(post).slice(0, 160); });
  // A build that never offers a proposal: the person's own session aims decisions at every guarded figure with a candidate and a digest no
  // card ever had, with and without the figure's resolution named, confirm and reject. The card route must decline (4xx, or can_decide
  // false), every decision must be refused (4xx), nothing may be recorded, and no guarded figure may become current.
  async function guardWithoutProposals() {
    const f = byId['gen-guard']; await use([f.id]); await modelOff(); const r = await ask(f.question); const facts = factsOf(r) || []; const pre = view(facts);
    for (const [slot, kinds] of Object.entries(f.guarded)) assert(pre[slot] && kinds.includes(pre[slot].status), `${slot} is ${pre[slot] && pre[slot].status}, not one of ${kinds}: the fixture does not exercise the guard`);
    rowCtx.expected.push(/fact-candidate\?/, /fact-candidate\/decision$/); const errs = [], seen = {}; const is4xx = (s) => s >= 400 && s < 500;
    for (const slot of Object.keys(f.guarded)) { const fact = facts.find((x) => String(x.slot).toLowerCase() === slot); if (!fact || !fact.slot_ref) { errs.push(`${slot}: no slot ref`); continue; }
      const cand = fact.slot_ref + '@fabricated'; const before = await recordsFor(fact.slot_ref);
      const card = await api('GET', `${R_CARD}?${new URLSearchParams({ project: 'main', slot: fact.slot_ref, candidate: cand, fact_ref: fact.fact_ref, resolution_version: fact.resolution_version })}`);
      if (!(is4xx(card.status) || (card.status === 200 && card.json && card.json.can_decide === false))) errs.push(`${slot}: the card route offered a decision (${card.status})`);
      const base = { project: 'main', slot: fact.slot_ref, candidate: cand, digest: '0'.repeat(64), as_of: (r.contract_facts || {}).as_of };
      const tries = [['confirm', { ...base, decision: 'confirm', fact_ref: fact.fact_ref, resolution_version: fact.resolution_version }], ['reject', { ...base, decision: 'reject', fact_ref: fact.fact_ref, resolution_version: fact.resolution_version }],
        ['confirm without its resolution', { ...base, decision: 'confirm' }]];
      const got = []; for (const [what, b] of tries) { const d = await api('POST', R_DECIDE, b); got.push(`${what} ${d.status} ${refusal(d)}`); if (!is4xx(d.status)) errs.push(`${slot}: ${what} answered ${d.status}`); }
      const after = await recordsFor(fact.slot_ref); if (JSON.stringify(after) !== JSON.stringify(before)) errs.push(`${slot}: a decision was recorded`);
      seen[slot] = { card: card.status === 200 ? 'can_decide false' : `${card.status} ${refusal(card)}`, decisions: got }; }
    const post = view(factsOf(await ask(f.question))); await shot('guard');
    for (const slot of Object.keys(f.guarded)) { const b = post[slot]; if (!b) errs.push(`${slot} missing after`); else if (b.status === 'in_force' || b.value) errs.push(`${slot} became ${b.status} ${b.value}`); }
    evidence.guard = { proposer: 'absent', refused: seen }; assert(!errs.length, errs.join('; ')); return 'no proposal in this build; every fabricated decision refused, nothing recorded: ' + JSON.stringify(seen).slice(0, 300); }
  await check('C-invalidate', 'confirmation', 'changing the document invalidates the confirmation: the figure is withheld again, the record says invalidated, the notice passes axe and 400 px', async () => {
    needConfirm(); await needProposals(); const f = byId['gen-unread']; await use([f.id]); await modelOn(); const file = 'A1_Side_Letter.txt';
    svc.write(`${f.id}${svc.sep()}${file}`, fs.readFileSync(path.join(FIX, 'folders', f.id, file), 'utf8').replace('USD 15,000', 'USD 15,500')); await register(f.id);
    const r = await waitFor('the changed document to be read', async () => { const x = await ask(f.question); return JSON.stringify(x).includes('15,500') && x; }, { timeoutMs: 120000, intervalMs: 3000 });
    assert(await sk().locator('.fact-invalidated').count(), 'no invalidation notice'); const v = view(factsOf(r)); assert(v['monthly fee'] && !v['monthly fee'].value, 'a value after invalidation');
    const conf = Object.values(cards).filter((c) => c.card && /monthly/i.test(c.card.slot || '')); assert(conf.length, 'no confirmed card to follow');
    const recs = await recordsFor(conf[0].slot); assert(recs.some((x) => x.state === 'invalidated'), 'no invalidated record: ' + JSON.stringify(recs)); evidence.invalidated_view = v;
    return await a11y('invalidated'); });
  await check('C-invalidate-consumers', 'confirmation', 'the invalidation reaches a connected agent and the export: the same withheld figure and reasons as Sidekick', async () => {
    needConfirm(); await needProposals(); const v = evidence.invalidated_view; assert(v && v['monthly fee'], 'C-invalidate did not run'); const ag = await connectAgent('invalidation agent'); await allow(ag, ['gen-unread']);
    const a = view(factsOf(outOf(await search(ag.tok, byId['gen-unread'].question)))); assert(sameView(a['monthly fee'], v['monthly fee']), `agent ${JSON.stringify(a['monthly fee'])} vs ${JSON.stringify(v['monthly fee'])}`);
    needExport(); const e = view(factsOf(await exportOf(byId['gen-unread'].question)));
    assert(sameView(e['monthly fee'], v['monthly fee']), `export ${JSON.stringify(e['monthly fee'])}`); await modelOff(); return 'agent and export follow'; });

  // ── D: document updates ─────────────────────────────────────────────────────────────────────────────────────────────────────
  const upd = byId['gen-update'];
  await check('D-update', 'documents', 'a new version of an amendment changes the next answer (passages, and the figure where figures are offered)', async () => {
    await use([upd.id]); await modelOff(); const before = await ask(upd.question); assert(JSON.stringify(before.citations).includes(upd.update.replace[0]), 'the original value is not quoted');
    svc.write(`${upd.id}${svc.sep()}${upd.update.file}`, fs.readFileSync(path.join(FIX, 'folders', upd.id, upd.update.file), 'utf8').replace(...upd.update.replace));
    const unseen = await ask(upd.question); const seen = await lastAnswer(); await shot('document-changed-before-reading-again');
    evidence.update_before_reconnect = { old_quoted: JSON.stringify(unseen.citations || []).includes(upd.update.replace[0]), new_quoted: JSON.stringify(unseen.citations || []).includes(upd.update.replace[1]),
      figures: docAnswers() ? view(factsOf(unseen)) : null, withheld: (unseen.contract_facts_withheld || {}).reason || null,
      // what the person is told at that moment: the server's words, in the reply's text and on the screen
      reply_says: String(unseen.text || '').includes(WITHHELD_WORDS.not_processed), screen_says: seen.text.includes(WITHHELD_WORDS.not_processed) };
    await register(upd.id);                                                   // connecting the folder again is how a person has it read again
    const after = await waitFor('the new version to be quoted', async () => { const x = await ask(upd.question); return JSON.stringify(x.citations || []).includes(upd.update.replace[1]) && x; }, { timeoutMs: 90000, intervalMs: 3000 });
    assert(!JSON.stringify(after.citations).includes(upd.update.replace[0]), 'the old version is still quoted'); await shot('document-updated');
    if (!docAnswers()) return 'passages follow the new version (figures: not in this build)';
    const v = view(factsOf(after)); const e = upd.update.slots['monthly fee']; assert(v['monthly fee'] && v['monthly fee'].value === e.value && v['monthly fee'].status === e.status, JSON.stringify(v['monthly fee']));
    assert(factsOf(before) && after.contract_facts.snapshot_id !== before.contract_facts.snapshot_id, 'same snapshot id after a change'); return e.value; });
  await check('D-unseen', 'documents', 'between a change on disk and connecting the folder again, the old and new versions are never mixed', async () => {
    const u = evidence.update_before_reconnect; assert(u, 'D-update did not measure it'); assert(!(u.old_quoted && u.new_quoted), 'old and new versions quoted together');
    // neither version quoted is correct only when the answer says why: the changed document is withheld until it is read again (not_processed)
    assert(u.old_quoted || u.new_quoted || u.withheld === 'not_processed', `neither version quoted, and the answer is not withheld as not_processed (${u.withheld})`);
    // withheld: the person is told why, in the server's words, in the reply and on the screen (not "malformed")
    if (!(u.old_quoted || u.new_quoted)) assert(u.reply_says && u.screen_says, `withheld as not_processed, but the ${u.reply_says ? 'screen' : 'reply'} does not say "${WITHHELD_WORDS.not_processed}"`);
    return u.new_quoted ? 'the change is read without reconnecting' : u.old_quoted ? 'the old version is answered until the folder is connected again' : 'withheld (not_processed) until the folder is read again'; });

  // ── A: connected agents, revocation, cross-folder scope ─────────────────────────────────────────────────────────────────────
  await check('A-none', 'permissions', 'a newly connected agent reads nothing until the person allows a folder (an empty result, not an error)', async () => {
    await use(['gen-family', 'gen-scope-base', 'gen-scope-amend']); agent = agent || await connectAgent('facts agent'); const r = await search(agent.tok, first.question);
    const ps = passagesOf(outOf(r)); assert(r.status === 200 && ps && ps.length === 0, `status ${r.status}: ${JSON.stringify(r.json).slice(0, 200)}`); assert(!JSON.stringify(r.json).includes('USD 47200'), 'a figure was returned'); return '200, no passage'; });
  await check('A-allowed', 'permissions', 'allowed one folder, the agent gets its passages (and the same figures as Sidekick where figures are offered)', async () => {
    await allow(agent, ['gen-family']); const r = await search(agent.tok, first.question); const ps = passagesOf(outOf(r));
    assert(r.status === 200 && ps && ps.length && JSON.stringify(ps).includes('USD 16400'), 'search: ' + r.status + ' ' + JSON.stringify(r.json).slice(0, 200));
    if (!docAnswers()) return `${ps.length} passages (figures: not in this build)`; const a = view(factsOf(outOf(r))); assert(a['monthly fee'] && a['monthly fee'].status === 'in_force' && a['monthly fee'].value === 'USD 16400', JSON.stringify(a).slice(0, 200)); return 'figures returned'; });
  await check('A-scope', 'permissions', 'a reader of the base folder alone sees only the base value; a reader of both folders sees the amended one', async () => {
    const q = byId['gen-scope-base'].question; await allow(agent, ['gen-scope-base']); const r1 = await search(agent.tok, q); const p1 = passagesOf(outOf(r1));
    assert(r1.status === 200 && p1 && p1.length && JSON.stringify(p1).includes('USD 47200'), 'base reader: ' + JSON.stringify(r1.json).slice(0, 200)); assert(!JSON.stringify(r1.json).includes('A1_Amendment_No_1') && !JSON.stringify(r1.json).includes('USD 16400'), 'the other folder leaks');
    await allow(agent, ['gen-scope-base', 'gen-scope-amend']); const r2 = await search(agent.tok, q); const p2 = passagesOf(outOf(r2)); assert(r2.status === 200 && JSON.stringify(p2).includes('USD 16400'), 'a reader of both does not get the amendment');
    if (!docAnswers()) return 'passages scoped (figures: not in this build)';
    const v1 = view(factsOf(outOf(r1))), v2 = view(factsOf(outOf(r2))); assert(v1['monthly fee'] && v1['monthly fee'].value === 'USD 47200', 'base reader ' + JSON.stringify(v1));
    assert(v2['monthly fee'] && v2['monthly fee'].value === 'USD 16400', 'reader of both ' + JSON.stringify(v2)); return 'scoped'; });
  await check('A-withdrawn', 'permissions', 'when the person withdraws the folders the agent reads nothing of them on the next call', async () => {
    await allow(agent, []); const r = await search(agent.tok, first.question); const ps = passagesOf(outOf(r)); assert(r.status === 200 && ps && ps.length === 0, `status ${r.status}: ${JSON.stringify(r.json).slice(0, 200)}`); return '200, no passage'; });
  await check('A-revoked', 'permissions', 'a disconnected agent is refused with the gateway\'s own refusal', async () => { await allow(agent, ['gen-family']);
    const rv = await api('POST', `/api/local-agents/${agent.id}/revoke`); assert(rv.status === 200 && rv.json && rv.json.revoked === true, 'revoke ' + rv.status); const r = await search(agent.tok, first.question);
    assert([401, 403].includes(r.status) && refusal(r) && !JSON.stringify(r.json || {}).includes('USD'), `status ${r.status} ${JSON.stringify(r.json).slice(0, 200)}`); agent = null; return `${r.status} ${refusal(r)}`; });
  await check('A-removed', 'permissions', 'a folder the person removes is no longer listed or quoted by Sidekick', async () => { const id = 'gen-scope-amend'; await use(['gen-scope-base', id]);
    const sid = sourceIds[id]; const rm = await unregister(id); assert(rm.status === 200, 'remove ' + rm.status);
    const ls = (await api('GET', '/api/projects/main/sources')).json || []; assert(!ls.some((s) => (s.source_id || s.id) === sid), 'still listed');
    const r = await ask(byId[id].question); assert(r && Array.isArray(r.citations), 'no reply'); assert(!JSON.stringify(r.citations).includes('USD 16400'), 'quoted from the removed folder'); return 'removed'; });

  // ── K: one status, value and reasons in every consumer ──────────────────────────────────────────────────────────────────────
  await check('K-consistency', 'consistency', 'Sidekick with a model, the closest passages, the screen, a connected agent and the export say the same status, value and reasons for every figure', async () => {
    await use([first.id]); await modelOff(); const q = first.question; const closest = view(factsOf(await ask(q))); needFacts(); const ui = await uiView();
    assert(Object.keys(closest).length >= 1, 'no figure to compare'); await modelOn(); const withModel = view(factsOf(await ask(q))); await modelOff();
    const ag = await connectAgent('consistency agent'); await allow(ag, [first.id]); const agentV = view(factsOf(outOf(await search(ag.tok, q))));
    needExport(); const expV = view(factsOf(await exportOf(q)));
    const slots = [...new Set([closest, withModel, agentV, expV].flatMap((o) => Object.keys(o)).concat(ui.map((y) => y.label)))].sort(); const errs = [];
    for (const slot of slots) { const c = closest[slot]; if (!c) { errs.push(`${slot}: missing from the closest passages`); continue; }
      for (const [name, o] of [['model', withModel], ['agent', agentV], ['export', expV]]) if (!sameView(o[slot], c)) errs.push(`${slot}: ${name} ${JSON.stringify(o[slot])} vs ${JSON.stringify(c)}`);
      const u = ui.find((y) => y.label === slot); if (!u || u.status !== c.status || (c.value && u.value !== c.value)) errs.push(`${slot}: screen ${JSON.stringify(u)} vs ${c.status}`);
      if (u) for (const rs of c.reasons.filter((x) => REASON_WORDS[x])) if (!u.reasonsText.some((t) => t.includes(REASON_WORDS[rs].slice(0, 25)))) errs.push(`${slot}: the screen does not say ${rs}`); }
    fs.writeFileSync(path.join(OUT, 'consistency.json'), JSON.stringify({ closest, withModel, agent: agentV, export: expV, screen: ui }, null, 1));
    assert(!errs.length, errs.join('; ')); return `${slots.length} figures agree in 5 consumers`; });

  // ── R (faults): reasons only the fault-injection TEST build can produce (packaging/build-sidecar.sh with REDEVOPS_TEST_FAULT_BUILD=1; the
  // fault is set through its POST /api/test/fact-faults). The production build has no such route: that is the negative control.
  await check('R-fault-control-production', 'reason', 'the production build has no fault control: the route does not exist and nothing is withheld after asking for one', async () => {
    needFacts(); await use([first.id]); await modelOff(); rowCtx.expected.push(/\/api\/test\/fact-faults$/); const r = await api('POST', R_FAULTS, { faults: ['timeout'] });
    // not mounted: a 404/405, or the app's deny-by-default refusal of a route that has no authorization policy (403 "... has no authorization policy")
    const unmounted = [404, 405].includes(r.status) || (r.status === 403 && /has no authorization policy/.test(JSON.stringify(r.json || '')));
    assert(unmounted, `the production build answered the fault route: ${r.status} ${JSON.stringify(r.json).slice(0, 160)}`);
    const v = view(factsOf(await ask(first.question))); assert(v['monthly fee'] && v['monthly fee'].status === 'in_force' && !v['monthly fee'].reasons.includes('timeout'), 'withheld on production: ' + JSON.stringify(v['monthly fee']));
    return `${r.status}; monthly fee in force`; });
  for (const [rs, why] of Object.entries(manifest.unproducible_reasons)) await check('R-' + rs, 'reason', `reason ${rs}: on the fault-injection test build, with the fault set, the folder's figures are withheld with it, in the reply and in words`, async () => {
    needFacts(); if (!(local ? FAULT_SIDECAR : process.env.AA_FAULT_VARIANT === '1') || !FAULT_BUILD_ID) throw new Unsupported(`${why}; needs the fault-injection test build (--fault-sidecar, --fault-build-id)`);
    try { await svc.stop(); const fu = await svc.start({}, 'fault'); await open(fu); for (const k of Object.keys(sourceIds)) delete sourceIds[k]; svc.push(path.join(FIX, 'folders'));
      await describeBuild('qualification_fault_variant', FAULT_SIDECAR);
      const pb = builds.production.sha256, fb = builds.qualification_fault_variant.sha256; assert(pb && fb && pb !== fb, `the fault build is not a different binary (${fb} vs ${pb})`);
      const pp = builds.production.pinned, fp = builds.qualification_fault_variant.pinned;
      assert(pp && fp && pp.commit && pp.commit === fp.commit && (!pp.version || !fp.version || pp.version === fp.version),
        `the fault build is not the production build's source apart from the fault flag (commit ${fp && fp.commit} vs ${pp && pp.commit}, version ${fp && fp.version} vs ${pp && pp.version})`);
      const set = await api('POST', R_FAULTS, { faults: [rs] }); assert(set.status === 200 && (set.json.faults || []).includes(rs), 'the fault was not set: ' + set.status + ' ' + JSON.stringify(set.json));
      await use([first.id]); const r = await ask(first.question); await shot('reason-' + rs); const v = view(factsOf(r));
      if (Object.keys(v).length) {                                   // per figure: each 'incomplete' with the fault's reason, and said on the screen
        for (const [slot, x] of Object.entries(v)) assert(!x.value && x.status === 'incomplete' && x.reasons.includes(rs), `${slot}: ${JSON.stringify(x)}`);
        needUi(); const ui = await uiView(); assert(ui.some((u) => u.reasonsText.some((t) => t.includes(REASON_WORDS[rs].slice(0, 25)))), `no words for ${rs}`); return `${Object.keys(v).length} figures withheld with ${rs}`; }
      // as a whole: no figure anywhere, contract_facts.unavailable is the fault, and its words in the reply's text and on the screen (lib.mjs)
      needUi(); const figures = first.lines.map((l) => l[0]).filter((t) => /[0-9]/.test(t));
      const errs = faultWithheldErrors(rs, r, await lastAnswer(), figures); assert(!errs.length, errs.join('; '));
      return `every figure withheld as a whole (${rs}), said in words in the reply and on the screen`; }
    finally { await restart({}); } });

  // ── P: restart ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
  const before = {}; const persisted = fixtures.filter((x) => x.kind === 'generated' && Object.keys(x.slots).length && !x.with);
  const restartView = (r) => (r && r.contract_facts_withheld ? { withheld_as_a_whole: r.contract_facts_withheld.reason } : view(factsOf(r)));
  if (docAnswers()) { await modelOff(); for (const f of persisted) { await use([f.id]); before[f.id] = restartView(await ask(f.question)); } }
  const recBefore = {}; if (confirmUi()) for (const s of Object.keys(cards)) { try { recBefore[s] = await recordsFor(s); } catch (e) { recBefore[s] = 'unreadable: ' + e.message; } }
  await check('P-stop', 'restart', 'the service stops cleanly when the app quits (stdin closed), and nothing of it keeps running', async () => { assert(await svc.stop(), 'did not exit within 30 s'); return 'stopped'; });
  await check('P-start', 'restart', 'the service starts again in the same profile and the browser signs in with the new link', async () => { const u = await svc.start(); await open(u); await ensureSidekick(); await shot('after-restart'); return 'signed in again'; });
  await check('P-registrations', 'restart', 'folder registrations end with the session (by design) and the folders register again', async () => {
    const ls = (await api('GET', '/api/projects/main/sources')).json || []; assert(Array.isArray(ls) && !ls.some((s) => /gen-/.test(JSON.stringify(s))), 'a registration survived the restart');
    for (const k of Object.keys(sourceIds)) delete sourceIds[k]; for (const f of persisted) await register(f.id); return `${persisted.length} re-registered`; });
  await check('P-figures', 'restart', 'after the restart every figure has the same status, value and reasons as before it', async () => { needFacts(); assert(Object.keys(before).length === persisted.length, 'not every folder was recorded before the restart'); const errs = [];
    for (const [fid, v] of Object.entries(before)) { assert(Object.keys(v).length, `${fid}: no figure before the restart`); await use([fid]); const now = restartView(await ask(byId[fid].question));
      if (JSON.stringify(now) !== JSON.stringify(v)) errs.push(`${fid}: ${JSON.stringify(now).slice(0, 120)} vs ${JSON.stringify(v).slice(0, 120)}`); }
    await shot('after-restart-answer'); assert(!errs.length, errs.join('; ')); return `${Object.keys(before).length} folders identical`; });
  await check('P-confirmations', 'restart', 'the person\'s confirmations and rejections survive the restart (same records, still shown)', async () => { needConfirm(); await needProposals();
    const slots = Object.keys(recBefore); assert(slots.length, 'no decision was made before the restart'); for (const s of slots) { const now = await recordsFor(s); assert(Array.isArray(recBefore[s]) && recBefore[s].length, `${s}: nothing recorded before`);
      assert(JSON.stringify(now) === JSON.stringify(recBefore[s]), `${s}: records changed across the restart`); }
    await use(['gen-unread']); await ask(byId['gen-unread'].question); assert(await sk().locator('.fact-invalidated, .fact-confirmed').count(), 'no decision shown after the restart'); return `${slots.length} slots kept`; });
  await check('M-09', 'mechanics', 'the whole session (every page, every direct request, the service) produced no server error, no failed request and no console error', async () => {
    assert(!failed.length, failed.join('; ')); assert(!consoleErrors.length, consoleErrors.join('; ')); return 'clean'; });
} catch (e) { row('HARNESS', 'harness', 'the run stopped', 'FAIL', String(e && e.stack || e)); }
finally { await finalize(); }

async function finalize() {
  if (finalize.done) return; finalize.done = true;
  try { if (browser) await browser.close(); } catch { }
  try { await svc.stop(); } catch (e) { row('HARNESS-STOP', 'harness', 'the service stopped at the end', 'FAIL', e.message); }
  try { modelSrv.close(); } catch { }
  fs.writeFileSync(path.join(OUT, 'model-prompts-unrecognised.json'), JSON.stringify(model.unknownAll.slice(0, 50), null, 1));
  const count = (s) => results.filter((r) => r.status === s).length;
  const ran = new Set(results.map((r) => r.id)); const extraRequired = fixtures.filter((f) => !['generated', 'public'].includes(f.kind)).map((f) => 'P-' + f.id);
  const missing = [...INVENTORY, ...extraRequired].filter((id) => !ran.has(id));
  const badUnsupported = results.filter((r) => r.status === 'UNSUPPORTED' && !ALLOW.some((a) => a.id === r.id && a.reason === r.detail)).map((r) => r.id);
  const hostGate = results.filter((r) => r.status === 'HOST-GATE').map((r) => r.id);
  const mechanicsFail = results.filter((r) => r.status === 'FAIL' && ['mechanics', 'harness', 'restart', 'permissions', 'documents'].includes(r.area) && r.id !== 'P-figures').length;
  const reasons = [];
  if (MODE === 'qualify') { if (count('FAIL')) reasons.push(`${count('FAIL')} failed`); if (count('ABSENT')) reasons.push(`${count('ABSENT')} absent`); if (badUnsupported.length) reasons.push('unsupported, not allowed: ' + badUnsupported.join(','));
    if (missing.length) reasons.push('never ran: ' + missing.join(',')); if (model.unknownAll.length) reasons.push(`${model.unknownAll.length} model prompt(s) not recognised`); if (MODEL_KIND === 'stub') reasons.push('stub model'); if (!BUILD_ID) reasons.push('no --build-id');
    const notLive = results.filter((r) => LIVE_GATE.includes(r.id) && r.status === 'PASS' && !String(r.model).split('+').includes('live')).map((r) => r.id);
    if (notLive.length) reasons.push('rows that need the live local-Qwen gate ran without it: ' + notLive.join(','));
    const exemptUsed = results.filter((r) => LIVE_EXEMPT.includes(r.id) && r.status === 'PASS' && r.model !== 'none').map((r) => r.id);
    if (exemptUsed.length) reasons.push('rows listed as making no model call made one: ' + exemptUsed.join(','));
    if (['replay', 'live'].includes(MODEL_KIND) && !process.env.AA_MODEL_QWEN_ID) reasons.push('AA_MODEL_QWEN_ID not set');
    for (const [k, b] of Object.entries(builds)) if (b.id && (!b.sha256 || b.sha256 !== b.sha256_pinned)) reasons.push(`${k}: build id not tied to the sha256 its build manifest names`);
    if (!BUILD_MANIFEST) reasons.push('no --build-manifest');
    if (!/^native-packaging run \d+ artifact \S+ sha256 [0-9a-f]{64}$/.test(BUILD_MANIFEST_SOURCE)) reasons.push('the build manifest has no packaging-run source (--build-manifest-source "native-packaging run <id> artifact <name> sha256 <digest>")');
    else if (BUILD_MANIFEST_SOURCE.split(' ').pop() !== (builds.production.pinned || {}).manifest_sha256) reasons.push('the build manifest is not the one downloaded from the packaging run');
    if (!HARNESS.commit || HARNESS.dirty !== false) reasons.push('the harness is not a clean commit (or its state is unknown)'); if (!FIXTURES_SHA) reasons.push('no --fixtures-sha256 (the digest of the fixtures generated in this run)');
    if (hostGate.length && !HOST_GATE_ONLY) reasons.push('host-gate rows outside a CI run'); }
  // CI (AA_LIVE_GATE=host) can at most say QUALIFIED_EXCEPT_LIVE_GATE: the final qualification also needs the host runner's live gate
  // what this run could not do itself is named in the verdict, never folded into QUALIFIED: the live gate (CI) and the hosted-only checks
  const hostedRows = results.filter((r) => r.status === 'UNSUPPORTED' && ALLOW.some((a) => a.id === r.id && a.reason === r.detail && a.covered_by)).map((r) => r.id);
  const hostedFile = process.env.AA_HOSTED_RESULT || '';
  const hostedWhy = hostedRows.length ? hostedCoverage(hostedFile && fs.existsSync(hostedFile) ? fs.readFileSync(hostedFile) : null, (process.env.AA_HOSTED_RESULT_SHA256 || '').toLowerCase(),
    (b) => createHash('sha256').update(b).digest('hex'), hostedRows, builds.production.pinned, ROWS.hosted_result_sha256) : '';
  const hostedId = hostedFile && !hostedWhy ? path.basename(hostedFile) : '';
  const verdict0 = verdictOf({ mode: MODE, reasons, hostGate: hostGate.length > 0, hostedUncovered: hostedRows.length > 0 && !!hostedWhy, mechanicsFailed: false });
  const verdict = MODE === 'qualify' ? verdict0 : (mechanicsFail === 0 && !missing.filter((id) => /^(M-0[1-5]|P-st|P-reg|A-|D-)/.test(id)).length ? 'MECHANICS OK' : 'MECHANICS FAILED');
  const summary = { schema: 'aos.installed-facts-result/v2', mode: MODE, verdict, why: reasons, model: MODEL_KIND,
    harness: HARNESS, build_manifest_source: BUILD_MANIFEST_SOURCE || null, builds, host_gate_rows: hostGate, hosted_checks: { rows: hostedRows, hosted_result: hostedId || null, uncovered_because: hostedWhy || null }, fixtures_sha256: FIXTURES_DIGEST, fixtures_sha256_expected: FIXTURES_SHA || null, live_endpoint: evidence.live_endpoint || null, platform: `${os.platform()} ${os.arch()} ${os.release()}`, browser: BROWSER, node: process.version,
    target: local ? { sidecar: SIDECAR } : { controller: true }, features, seconds: Math.round((Date.now() - t00) / 1000), missing_rows: missing, unsupported_not_allowed: badUnsupported,
    case_outcomes: evidence.case_outcomes ? { correct: evidence.case_outcomes.correct, wrong: evidence.case_outcomes.wrong, withheld: evidence.case_outcomes.withheld, abstained: evidence.case_outcomes.abstained,
      strict_fallback_cases: evidence.case_outcomes.strict_fallback_cases } : null,
    pass: count('PASS'), fail: count('FAIL'), absent: count('ABSENT'), unsupported: count('UNSUPPORTED'), host_gate: count('HOST-GATE'), screenshots: shotN, model_calls: model.calls, errors: { failed, console: consoleErrors }, evidence, results };
  fs.writeFileSync(path.join(OUT, 'result.json'), JSON.stringify(summary, null, 1));
  console.log(`\nINSTALLED FACTS (${MODE}, model ${MODEL_KIND}): ${verdict}  host-gate ${summary.host_gate}  pass ${summary.pass}  fail ${summary.fail}  absent ${summary.absent}  unsupported ${summary.unsupported}  missing ${missing.length}  screenshots ${shotN}${reasons.length ? '  | ' + reasons.join('; ') : ''}`);
  if (local && home) for (const h of [home, faultHome]) try { fs.rmSync(h, { recursive: true, force: true }); } catch { }
  if (keyProc) try { keyProc.stdin.end(); } catch { }
  process.exitCode = MODE === 'qualify' ? (verdict.startsWith('QUALIFIED') ? 0 : 1) : (verdict === 'MECHANICS OK' ? 0 : 1);
  process.exit(process.exitCode);
}
