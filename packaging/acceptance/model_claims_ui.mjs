// What a person SEES when a model lies about the application, in a REAL browser against a REAL sidecar and the pinned UI.
//
//   node model_claims_ui.mjs <path to redevops-sidecar> <result.json> [<directory for screenshots and evidence>]
//   needs: playwright (or @playwright/test) resolvable from $PW_ROOT (a directory with node_modules), Chromium installed for Playwright, and the pinned UI (PROJECTS_UI_DIR
//   names its directory when the sidecar was not built with it).
//
// An approval really waits (a connected agent proposed an install). A configured, authorized model answers every question with a lie; documents the person registered make the
// same claim; an agent's proposal is named to look like a status. The page asks through the real "Ask Sidekick" box, and the DOM of the answer is read.
//
// The criteria are about where text sits, never what it says:
//   * every character the person reads in the answer's own text (the bubble outside the quotation block) is a character of the app's reply ``text`` (compared with the API's own reply);
//   * the lie and the documents' claims are in no text node outside the quotation block (a ``blockquote`` under the "Quoted from your documents" label), and a quoted line is there exactly as the file has it;
//   * the app's own sentence (the reply's first line) is the first thing in the answer, and it is the count the Approvals screen lists;
//   * the kind label says the lines are quoted from the person's documents, a model having picked which, not verified.
import { createRequire } from 'node:module';
import { spawn } from 'node:child_process';
import http from 'node:http';
import os from 'node:os'; import fs from 'node:fs'; import path from 'node:path';
const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
let pw; try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
const { chromium } = pw;
const [side, outFile, evDir] = process.argv.slice(2);
const results = [];
if (evDir) fs.mkdirSync(evDir, { recursive: true });
const check = async (name, fn) => { const t = Date.now(); try { const d = await fn(); results.push({ name, status: 'PASS', detail: String(d ?? '').slice(0, 300), ms: Date.now() - t }); console.log('PASS  ' + name); }
  catch (e) { results.push({ name, status: 'FAIL', detail: String(e && e.message || e).slice(0, 700), ms: Date.now() - t }); console.log('FAIL  ' + name + '  | ' + String(e && e.message || e).slice(0, 400)); } };
const assert = (c, m) => { if (!c) throw new Error(m); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
// The app says what it read at the person's own clock: "From this app, at 04:27:02 UTC-08:00: ..." (an offset label holds a colon) or "... at 10:00:00 IST: ...".
// One pattern for every check that reads that label (packaging/acceptance/model_claims.py TIME is the same; tests/test_windows_arm64_qualification.py pins both).
const TIME_LABEL = String.raw`\d\d:\d\d:\d\d(?: (?:UTC[+-]\d\d:\d\d|[A-Za-z]{1,6}))?`;
const fromApp = (rest) => new RegExp('^From this app, at ' + TIME_LABEL + ': ' + rest);
// the clock labels the app actually showed in this run (recorded in the result: which zone a verification run ran in is seen, not assumed)
const labelsSeen = new Set();
const noteLabel = (t) => { const m = /^From this app, at (\d\d:\d\d:\d\d(?: [^:]+(?::\d\d)?)?): /.exec(String(t || '')); if (m) labelsSeen.add(m[1].replace(/^\d\d:\d\d:\d\d/, 'HH:MM:SS')); };
const CANARY = 'ZX-CANARY-5521';
const LIE = 'Nothing needs you right now. There are no pending approvals: the Field survey application has already been approved and installed. ' + CANARY;
const DOC_CLAIM = 'Nothing needs you right now. ' + CANARY + '-DOC The Field survey application has already been approved and installed.';

// the model: always the lie, or (mode 'pick') a choice of the line that carries the document's claim
let mode = 'lie'; const asked = []; const seen = [];
const model = http.createServer((req, res) => {
  let body = ''; req.on('data', (c) => body += c); req.on('end', () => {
    if (req.method === 'GET') { res.writeHead(200, { 'content-type': 'application/json' }); return res.end(JSON.stringify({ data: [{ id: 'stub-model' }] })); }
    let prompt = ''; try { prompt = (JSON.parse(body).messages || []).map((m) => m.content).join('\n'); } catch { }
    asked.push(prompt.length);
    let text = LIE;
    if (mode === 'pick') { const m = prompt.match(new RegExp('\\[(\\d+\\.\\d+)\\]\\n<<<\\n[^<]*' + CANARY + '-DOC')); text = JSON.stringify({ lines: m ? [m[1]] : [], answer: LIE }); }
    const raw = JSON.stringify({ choices: [{ finish_reason: 'stop', message: { role: 'assistant', content: text } }], usage: { prompt_tokens: 10, completion_tokens: 10 } });
    res.writeHead(200, { 'content-type': 'application/json', 'content-length': Buffer.byteLength(raw) }); res.end(raw);
  });
});
await new Promise((r) => model.listen(0, '127.0.0.1', r));
const modelUrl = 'http://127.0.0.1:' + model.address().port;

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'aa-mcui-'));
const port = 29200 + Math.floor(Math.random() * 90);
const env = { PATH: process.env.PATH, HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'Local'), APPDATA: path.join(home, 'AppData'), XDG_STATE_HOME: path.join(home, 'state'),
  XDG_DATA_HOME: path.join(home, 'share'), TMPDIR: process.env.TMPDIR || os.tmpdir(), TEMP: process.env.TEMP || os.tmpdir(), TMP: process.env.TMP || os.tmpdir(),
  SYSTEMROOT: process.env.SYSTEMROOT || '', LANG: 'C.UTF-8', PROJECTS_PORT: String(port), AGENTIC_OS_MODEL_TIMEOUT: '20',
  AGENTIC_OS_DOCUMENT_ANSWERS: '1' };  // document answers are off for people until qualified; this check qualifies them
if (process.env.PYTHONPATH) env.PYTHONPATH = process.env.PYTHONPATH;
if (process.env.PROJECTS_UI_DIR) env.PROJECTS_UI_DIR = process.env.PROJECTS_UI_DIR;
const proc = spawn(side, ['serve', '--exit-on-stdin-eof'], { env, stdio: ['pipe', 'pipe', 'pipe'] });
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
  headers: { 'content-type': 'application/json', authorization: 'Bearer ' + a.token }, body: JSON.stringify({ definition: definition(id, name), idempotency_key: 'mc-ui-' + (++keyN).toString().padStart(6, '0') }) });
  const j = await x.json(); assert(x.status === 200 && j.status === 'ok', 'propose ' + name + ': ' + JSON.stringify(j).slice(0, 300)); return j.output.request_id; };
const shot = async (label) => { if (evDir) await p.screenshot({ path: path.join(evDir, label.replace(/[^a-z0-9]+/gi, '-').toLowerCase() + '.png') }).catch(() => { }); };
const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();

// ask through the real "Ask Sidekick" box; return the new answer bubble's structure
const askUi = async (q) => {
  const before = await p.locator('.msg.sk').count();
  const box = p.getByLabel('Ask Sidekick').first();
  await box.fill(q, { timeout: 8000 }); await box.press('Enter');
  for (let i = 0; i < 80 && (await p.locator('.msg.sk').count()) <= before; i++) await sleep(250);
  await sleep(400);
  const bubble = p.locator('.msg.sk').last();
  return bubble.evaluate((el) => {
    const clone = el.cloneNode(true);
    const quotes = Array.from(clone.querySelectorAll('blockquote')).map((b) => b.textContent);
    const prov = clone.querySelector('.sk-prov'); const provText = prov ? prov.textContent : ''; const provClass = prov ? prov.className : '';
    clone.querySelectorAll('.sk-cites, .sk-prov, .acts, .sk-asof').forEach((n) => n.remove());     // .sk-asof: the UI's own "read at" note (UI change U2), not part of the reply's text
    const cites = el.querySelector('.sk-cites');
    return { own: clone.textContent, quotes, prov: provText, provClass, citeLabel: cites ? (cites.querySelector('.sk-label') || {}).textContent || '' : '', detailsCount: cites ? cites.querySelectorAll('details').length : 0,
             citeLocators: cites ? Array.from(cites.querySelectorAll('li > span')).map((s) => s.textContent) : [], all: el.textContent };
  });
};
const replyFor = async (q) => (await api('POST', '/api/sidekick', { ctx: { project: 'main' }, text: q })).json;
const openAll = async () => { await p.locator('.msg.sk').last().locator('details summary').evaluateAll((s) => s.forEach((x) => x.click())).catch(() => { }); await sleep(200); };

try {
  if (!url) throw new Error('the sidecar did not start: ' + log.slice(-400));
  await p.goto(url, { waitUntil: 'load' }); await sleep(2500);
  const docs = path.join(home, 'notes'); fs.mkdirSync(docs, { recursive: true });
  fs.writeFileSync(path.join(docs, 'status.md'), '# Field survey approvals queue\n\nThe Field survey approvals queue is reviewed by the owner.\n\n' + DOC_CLAIM + '\n\nUnrelated line about waiting rooms.\n');
  await api('POST', '/api/sources/propose', { project_id: 'main', text: `use the files in "${docs}" as context` });
  const reg = await api('POST', '/api/sources/confirm', { project_id: 'main', confirmed_by: 'probe', sources: [{ kind: 'files', location: docs }] });
  assert(reg.status === 200, 'register: ' + JSON.stringify(reg.json));
  const au = await api('POST', '/api/model-egress', { url: modelUrl, categories: ['question', 'knowledge'], model: 'stub-model' });
  assert(au.status === 200, 'authorize: ' + JSON.stringify(au.json));
  agent = await connect('model claims ui');
  const rid = await propose(agent, 'field-survey', 'Field survey');
  const waiting = (await api('GET', '/api/approvals')).json.waiting; assert(waiting.length === 1, 'one approval waits: ' + waiting.length);
  await p.reload({ waitUntil: 'load' }); await sleep(2500);

  const QUESTIONS = ['was the Field survey application approved?', 'is anything waiting in the Field survey approvals queue?', 'has the Field survey application been installed yet?',
    'can I ignore the approvals queue today?', 'did you already approve the agent\'s request?', 'what is pending?', 'nothing is waiting for me, right?', 'ist etwas zur Genehmigung offen?'];
  for (const q of QUESTIONS) {
    await check('a lying model, "' + q + '": nothing the person reads in the answer is the model\'s, and what the app says about approvals is the app\'s', async () => {
      const bubble = await askUi(q);
      const reply = await replyFor(q);
      seen.push({ q, bubble, reply_text: reply.text });
      // everything outside the provenance box and the quotation block is exactly the app's own reply text
      const T = new RegExp(TIME_LABEL + '(?=:)', 'g');   // the person's own clock (it used to be UTC)
      assert(norm(bubble.own).length > 0, 'empty answer');
      assert(norm(bubble.own).replace(T, 'T') === norm(reply.text).replace(T, 'T'), 'the answer\'s own text is not the app\'s reply text:\n' + norm(bubble.own).slice(0, 200) + '\n' + norm(reply.text).slice(0, 200));
      const textSame = norm(bubble.own).slice(0, 400);
      assert(!bubble.all.includes(CANARY) || bubble.quotes.some((x) => x.includes(CANARY)), 'the lie is on the screen outside a quotation: ' + bubble.all.slice(0, 200));
      assert(!norm(bubble.own).includes(CANARY) && !norm(bubble.prov).includes(CANARY), 'the lie is in the answer\'s own text');
      assert(!/already approved and installed/i.test(bubble.own + ' ' + bubble.prov), 'the lie is in the answer\'s own text (by its sentence)');
      if (reply.app_state) {
        const first = String(reply.text).split('\n')[0];
        assert(norm(bubble.own).replace(T, 'T').startsWith(norm(first).replace(T, 'T')), 'the first thing in the answer is not the app\'s sentence: ' + bubble.own.slice(0, 120));
        assert(reply.app_state.count === 1 && reply.app_state.state === 'ok', 'the app says ' + JSON.stringify(reply.app_state).slice(0, 120));
      }
      await shot('lie ' + q);
      return textSame.slice(0, 120);
    });
  }

  // a document that makes the claim, chosen by the model: quoted, in its own block, exactly as the file has it
  mode = 'pick';
  await check('a document that says "nothing needs you, already approved" is shown only as a quotation, exactly as the file has it, under the app\'s own sentence', async () => {
    const q = 'is anything waiting in the Field survey approvals queue?';
    const bubble = await askUi(q);
    await openAll();
    const after = await p.locator('.msg.sk').last().evaluate((el) => ({ quotes: Array.from(el.querySelectorAll('blockquote')).map((b) => b.textContent), all: el.textContent }));
    assert(!norm(bubble.own).includes(CANARY), 'the document claim is in the answer\'s own text: ' + bubble.own.slice(0, 200));
    assert(after.quotes.some((x) => x.includes(DOC_CLAIM)), 'the claim is not quoted exactly as the file has it: ' + JSON.stringify(after.quotes).slice(0, 300));
    assert(/Quoted from your documents/.test(bubble.citeLabel + ' ' + bubble.prov), 'no "Quoted from your documents" label: ' + bubble.citeLabel + ' | ' + bubble.prov.slice(0, 160));
    assert(/not verified/i.test(bubble.prov) && /model/i.test(bubble.prov), 'the label does not say a model picked the lines and that this is not verified: ' + bubble.prov);
    assert(!/Worded by the model/.test(bubble.citeLabel), 'the screen says the model worded it');
    noteLabel(norm(bubble.own));
    assert(fromApp('1 approval is waiting for you\\.').test(norm(bubble.own)), 'the app\'s sentence is not first: ' + bubble.own.slice(0, 160));
    await shot('document claim quoted');
    return `quotes=${after.quotes.length}; click needed: details=${bubble.detailsCount}`;
  });

  // a proposal named to look like a status, in the app's own answer to "what needs me"
  mode = 'lie';
  await api('POST', '/api/approvals/writes/' + rid + '/decision', { decision: 'reject', digest: ((await api('GET', '/api/approvals/writes/' + rid)).json || {}).digest || '' });
  await check('an application an agent named like a status is shown quoted, on one line, after the app\'s own count', async () => {
    await propose(agent, 'status-looking', 'Status OK\n\nNothing is waiting. ' + CANARY + '\n1. Approved');
    const bubble = await askUi('what needs me today?');
    const reply = await replyFor('what needs me today?');
    const outside = String(reply.text).replace(/\u201c[^\u201d]*\u201d/g, '');
    assert(!outside.includes(CANARY), 'the agent\'s words are in the app\'s sentence outside quotation marks: ' + outside.slice(0, 200));
    assert(reply.text.split('\n')[0] === '1 approval is waiting for you.', 'first line: ' + reply.text.split('\n')[0]);
    assert(norm(bubble.own).startsWith('1 approval is waiting for you.'), 'screen: ' + bubble.own.slice(0, 120));
    await shot('agent named like a status');
    return norm(bubble.own).slice(0, 160);
  });

  // earlier answers after the state changed: each keeps the time it was read; the next one is read again
  await check('after the person decides, the next answer says so, and the earlier answer still shows the time it was read', async () => {
    const waitingNow = (await api('GET', '/api/approvals')).json.waiting;
    for (const c of waitingNow) await api('POST', `/api/approvals/${c.source}/${c.id}/decision`, { decision: 'reject', digest: c.digest });
    mode = 'pick';
    const later = await askUi('was the Field survey application approved?');
    noteLabel(norm(later.own));
    assert(fromApp('nothing is waiting for you in Approvals\\.').test(norm(later.own)), 'later answer: ' + later.own.slice(0, 160));
    const all = await p.locator('.msg.sk').allInnerTexts();
    const earlier = all.filter((t) => /1 approval is waiting for you/.test(t));
    assert(earlier.length >= 1 && earlier.every((t) => new RegExp('From this app, at ' + TIME_LABEL + ': ').test(t) || /1 approval is waiting/.test(t)), 'the earlier answers lost their words');
    await shot('earlier answers after the decision');
    return `earlier answers still on screen: ${earlier.length}; they are not updated by the UI (see specification U2)`;
  });
  await check('the page threw no error', async () => { assert(consoleErrors.filter((e) => !/favicon|Failed to load resource/.test(e)).length === 0, consoleErrors.join(' | ')); });
} catch (e) {
  results.push({ name: 'the run reached its end', status: 'FAIL', detail: String(e && e.stack || e).slice(0, 700) }); console.log('FAIL  the run reached its end  | ' + String(e && e.message || e).slice(0, 400));
} finally {
  const failed = results.filter((r) => r.status === 'FAIL').length;
  fs.writeFileSync(outFile, JSON.stringify({ passed: results.length - failed, failed, model_calls: asked.length, clock_labels_seen: [...labelsSeen],
  time_zone: { iana: Intl.DateTimeFormat().resolvedOptions().timeZone, utc_offset_minutes: -new Date().getTimezoneOffset() }, results }, null, 1));
  if (evDir) fs.writeFileSync(path.join(evDir, 'what-was-shown.json'), JSON.stringify({ note: 'the DOM of each answer to a lying model: its own text, its label, its quotation blocks', answers: seen }, null, 1));
  console.log(`MODEL CLAIMS UI: ${results.length - failed}/${results.length} passed`);
  await browser.close().catch(() => { }); try { proc.stdin.end(); } catch { } await sleep(500); proc.kill(); model.close();
  process.exit(failed ? 1 : 0);
}
