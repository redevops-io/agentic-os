// The "Your context" screens and the Sidekick follow-up and citation cards, driven in a REAL browser against the REAL backend (an installed sidecar), with a
// real accessibility scan of every screen. The unit tests of the UI use a mocked server; this is where a wrong guess about a response shape would show.
//
//   node context_ui.mjs <path to redevops-sidecar> <result.json> [<directory of a built Projects UI to serve instead of the bundled one>]
//   needs: playwright (or @playwright/test) and axe-core resolvable from $PW_ROOT (a directory with node_modules), Chromium installed for Playwright.
//
// The sidecar runs in a throwaway profile. The page is the only client: it signs in with the one-time launch code, and the data the checks need
// (three applications and their records, a folder of notes) is put in through the product's own routes by the page's own session.
import { createRequire } from 'node:module';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import os from 'node:os'; import fs from 'node:fs'; import path from 'node:path';
import { waitFor, watch, settled, exited } from './waits.mjs';
const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
let pw; try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
const { chromium } = pw;
const axeSrc = fs.readFileSync(require.resolve('axe-core/axe.min.js'), 'utf8');
const [side, outFile, uiDir] = process.argv.slice(2);
const results = []; const t00 = Date.now();
const check = async (name, fn) => { const t = Date.now(); try { const d = await fn(); results.push({ name, status: 'PASS', detail: String(d ?? '').slice(0, 300), ms: Date.now() - t }); console.log('PASS  ' + name); }
  catch (e) { results.push({ name, status: 'FAIL', detail: String(e && e.message || e).slice(0, 500), ms: Date.now() - t }); console.log('FAIL  ' + name + '  | ' + String(e && e.message || e).slice(0, 300)); } };
const assert = (c, m) => { if (!c) throw new Error(m); };

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'aa-ctxui-'));
const docs = path.join(home, 'my notes');                       // inside the profile (the folder policy), with a space in the name
fs.mkdirSync(docs);
fs.writeFileSync(path.join(docs, 'pricing-rules.md'), '# Our pricing rules\nThe enterprise discount ceiling is 17 percent.\n');
const port = 29000 + Math.floor(Math.random() * 900);
const env = { PATH: process.env.PATH, HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'Local'), APPDATA: path.join(home, 'AppData'), XDG_STATE_HOME: path.join(home, 'state'),
  XDG_DATA_HOME: path.join(home, 'share'), TMPDIR: process.env.TMPDIR || os.tmpdir(), TEMP: process.env.TEMP || os.tmpdir(), TMP: process.env.TMP || os.tmpdir(),
  SYSTEMROOT: process.env.SYSTEMROOT || '', LANG: 'C.UTF-8', PROJECTS_PORT: String(port),
  AGENTIC_OS_DOCUMENT_ANSWERS: '1' };  // document answers are off for people until qualified; this check qualifies them
if (uiDir) env.PROJECTS_UI_DIR = path.resolve(uiDir);
const proc = spawn(side, ['serve', '--exit-on-stdin-eof'], { env, stdio: ['pipe', 'pipe', 'pipe'] });
let log = ''; proc.stdout.on('data', (d) => log += d); proc.stderr.on('data', (d) => log += d);
let url; for (let i = 0; i < 120 && !url && proc.exitCode === null; i++) { await new Promise((r) => setTimeout(r, 1000)); const m = log.match(/https?:\/\/127\.0\.0\.1:\d+\/#lc=[A-Za-z0-9_-]+/); if (m) url = m[0]; }
const origin = url ? new URL(url).origin : '';
const browser = await chromium.launch();
const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
const p = await ctx.newPage(); watch(p);
const consoleErrors = [], failed = [];
p.on('console', (m) => { if (m.type() === 'error') consoleErrors.push(m.text().slice(0, 200)); });
p.on('pageerror', (e) => consoleErrors.push('pageerror: ' + String(e).slice(0, 200)));
p.on('response', (r) => { if (r.status() >= 400 && r.url().startsWith(origin)) failed.push(r.status() + ' ' + r.request().method() + ' ' + new URL(r.url()).pathname); });
const api = (method, route, body) => p.evaluate(async ([m, r, b]) => { const x = await fetch(r, { method: m, headers: { 'content-type': 'application/json' }, body: b === undefined ? undefined : JSON.stringify(b) });
  let j = null; try { j = await x.json(); } catch { } return { status: x.status, json: j }; }, [method, route, body]);
const canon = (v) => Array.isArray(v) ? '[' + v.map(canon).join(',') + ']' : v && typeof v === 'object' ? '{' + Object.keys(v).sort().map((k) => JSON.stringify(k) + ':' + canon(v[k])).join(',') + '}' : JSON.stringify(v);
const bundle = (id, name, coll, fields, rows = []) => { const definition = { schema: 'aos.app-definition/v1', id, name, version: 1, summary: name + ' for the acceptance run.', capabilities: [],
  state: { collections: [{ name: coll, max_records: 100, fields }] }, views: [{ id: 'main', title: name, blocks: [{ type: 'records', collection: coll, columns: fields.map((f) => f.name).slice(0, 3) }] }] };
  const state = rows.length ? { [coll]: rows.map((v, i) => ({ id: `rec_${id}_${i}`, values: v, revision: 1, updated_by: 'acceptance', updated_at: 1700000000 + i })) } : {};
  return { schema: 'aos.app-bundle/v1', definition, state, from_tenant: 'local', exported_by: 'acceptance', exported_at: 1700000000, content_sha256: createHash('sha256').update(canon({ definition, state }), 'utf8').digest('hex') }; };
const tab = async (name) => { const t = p.getByRole('tab', { name, exact: true }); await t.click(); await waitFor('the tab "' + name + '" to be selected', async () => (await t.getAttribute('aria-selected')) === 'true'); await settled(p, 'the tab "' + name + '"', { quietMs: 400 }); };
const axe = async (label) => { await p.evaluate(axeSrc); const r = await p.evaluate(async () => await window.axe.run(document, { runOnly: ['wcag2a', 'wcag2aa'] }));
  const bad = r.violations.filter((v) => ['serious', 'critical'].includes(v.impact)); assert(bad.length === 0, label + ': ' + bad.map((v) => v.id + ' x' + v.nodes.length).join(', ')); return `${r.violations.length} minor, 0 serious/critical`; };

try {
  assert(url, 'the sidecar did not print its URL:\n' + log.slice(-800));
  await p.goto(url); await p.waitForLoadState('networkidle');
  await check('the installed app offers "Your context" (the build answers context: true)', async () => {
    const f = (await api('GET', '/api/desktop')).json; assert(f && f.context === true, 'features: ' + JSON.stringify(f));
    await p.locator('a,button').filter({ hasText: /Your context/ }).first().click(); await p.getByRole('tablist', { name: 'Your context' }).waitFor({ timeout: 15000 }); return 'nav entry present';
  });
  const tabs = ['What Sidekick knows', 'Add or edit', 'Workflows you define', 'What Sidekick will use', 'Import and export', 'Your folders', 'Where your words may go', 'Remove everything'];
  const panels = new Map();
  for (const t of tabs) await check(`screen "${t}" loads from the real backend with no failed request, no console error and no serious accessibility violation`, async () => {
    const f0 = failed.length, c0 = consoleErrors.length; await tab(t); await settled(p, 'the screen "' + t + '"', { quietMs: 500 });
    assert(failed.length === f0, 'failed requests: ' + failed.slice(f0).join('; ')); assert(consoleErrors.length === c0, 'console: ' + consoleErrors.slice(c0).join('; '));
    const panel = (await p.locator('.ctx-panel').innerText()).trim(); assert(panel, 'the tab shows an empty panel'); assert(!panels.has(panel), 'the panel is the one of "' + panels.get(panel) + '": this tab showed nothing of its own'); panels.set(panel, t);
    return await axe(t);
  });
  await check('data comes in through the product: three applications with records, and a registered folder', async () => {
    const st = (b) => b.state === undefined ? 0 : 0;
    const bs = [bundle('deals', 'Deals', 'deals', [{ name: 'customer', type: 'text', required: true }, { name: 'amount', type: 'number' }, { name: 'status', type: 'choice', choices: ['open', 'won', 'lost'], required: true }],
        [{ customer: 'Acme', amount: 12000, status: 'won' }, { customer: 'Big Corp', amount: 90000, status: 'won' }]),
      bundle('onboarding', 'Onboarding', 'tasks', [{ name: 'title', type: 'text', required: true }, { name: 'owner', type: 'text' }, { name: 'due', type: 'date' }]),
      bundle('invoices', 'Invoices', 'drafts', [{ name: 'customer', type: 'text', required: true }, { name: 'amount', type: 'number' }, { name: 'terms', type: 'text' }])];
    for (const b of bs) { const r = await api('POST', '/api/applications-import', { bundle: b, digest: b.content_sha256 }); assert(r.status === 200, 'import ' + b.definition.id + ': ' + JSON.stringify(r.json)); }
    const pr = await api('POST', '/api/sources/propose', { project_id: 'main', text: `use the files in "${docs}" as context` }); assert(pr.status === 200, 'propose ' + JSON.stringify(pr.json));
    const cf = await api('POST', '/api/sources/confirm', { project_id: 'main', confirmed_by: 'acceptance', sources: [{ kind: 'files', location: docs }] }); assert(cf.status === 200, 'confirm ' + JSON.stringify(cf.json)); return 'ok';
  });
  await p.reload(); await p.waitForLoadState('networkidle');
  const open = async (t) => { await p.locator('a,button').filter({ hasText: /Your context/ }).first().click(); await p.getByRole('tablist', { name: 'Your context' }).waitFor(); await tab(t); };

  await check('a preference made in the form is saved by the real backend and listed in plain words', async () => {
    await open('Add or edit');
    const sel = p.getByLabel('What would you like to customise'); const opts = await sel.locator('option').evaluateAll((os) => os.map((o) => ({ v: o.value, t: o.textContent })));
    const target = opts.find((o) => /follow-?ups/i.test(o.t || '')); assert(target, 'no follow-up workflow among: ' + JSON.stringify(opts)); await sel.selectOption(target.v);
    await p.getByLabel(/Who new follow-up records are assigned to/).fill('Alex'); await p.getByRole('button', { name: 'Save', exact: true }).click();
    await waitFor('the saved preference in the backend', async () => ((await api('GET', '/api/context/entries')).json.entries || []).some((e) => e.key === 'followup.owner')); await settled(p, 'the screen after Save', { quietMs: 800 });
    const rows = (await api('GET', '/api/context/entries')).json.entries; assert(rows.some((e) => e.key === 'followup.owner' && e.value === 'Alex' && e.enabled), 'not saved: ' + JSON.stringify(rows));
    await tab('What Sidekick knows'); const body = await p.locator('.ctx-panel').innerText(); assert(!/followup\.owner|uc_[0-9a-f]+/.test(body), 'a key or id is shown: ' + body.slice(0, 200)); return body.slice(0, 120);
  });
  await check('a workflow built in the form is exactly the rule the backend accepts, and Sidekick then proposes from it', async () => {
    await open('Workflows you define');
    await p.getByLabel('Name of the workflow').fill('When a deal is won');
    await p.getByLabel('In this application').selectOption('deals'); await p.getByLabel('A new or changed item in this list').selectOption('deals'); await p.getByLabel('Where this field').selectOption('status');
    await p.getByLabel('is', { exact: true }).selectOption('won');
    await p.getByLabel('Step 1: application').selectOption('onboarding'); await p.getByLabel('Step 1: list').selectOption('tasks');
    await p.getByLabel(/^Step 1: Title/).fill('Onboard {customer}'); await p.getByLabel(/^Step 1: Owner/).fill('{owner}');
    await p.getByRole('button', { name: 'Add another step' }).click();
    await p.getByLabel('Step 2: application').selectOption('invoices'); await p.getByLabel('Step 2: list').selectOption('drafts');
    await p.getByLabel(/^Step 2: Customer/).fill('{customer}'); await p.getByLabel(/^Step 2: Amount/).fill('{amount}');
    await p.getByRole('button', { name: 'Save workflow' }).click();
    await waitFor('the saved workflow in the backend', async () => ((await api('GET', '/api/context/entries')).json.entries || []).some((e) => e.key === 'followup.rules')); await settled(p, 'the screen after Save workflow', { quietMs: 800 });
    const rule = (await api('GET', '/api/context/entries')).json.entries.find((e) => e.key === 'followup.rules'); assert(rule, 'no workflow saved');
    assert(rule.value.when.app === 'deals' && rule.value.when.equals === 'won' && rule.value.then.length === 2 && rule.value.then[0].values.title === 'Onboard {customer}', JSON.stringify(rule.value));
    const pr = (await api('POST', '/api/workflows/followup/propose', {})).json; assert(pr.proposals.length === 2 && pr.proposals[0].steps.every((s) => s.status === 'proposed'), JSON.stringify(pr).slice(0, 300)); return JSON.stringify(rule.value.when);
  });
  await check('"What Sidekick will use" explains the owner preference from the real backend', async () => {
    await open('What Sidekick will use'); await settled(p, 'the explain screen', { quietMs: 300 });
    const sel = p.locator('.ctx-panel select').first(); const opts = await sel.locator('option').evaluateAll((os) => os.map((o) => ({ v: o.value, t: o.textContent })));
    const t = opts.find((o) => /follow-?ups/i.test(o.t || '')); assert(t, 'no workflow to explain among ' + JSON.stringify(opts)); await sel.selectOption(t.v);
    await waitFor('the explanation to name the owner', async () => /Alex/.test(await p.locator('.ctx-panel').innerText()), { timeoutMs: 20000 }); await settled(p, 'the explanation', { quietMs: 800 });
    const txt = await p.locator('.ctx-panel').innerText(); assert(/Alex/.test(txt), 'the owner is not shown: ' + txt.slice(0, 300)); return txt.slice(0, 120);
  });
  await check('Sidekick shows the follow-up cards; applying ONE step writes only that step', async () => {
    await p.getByLabel('Ask Sidekick').fill('what follow-ups do I owe after the won deals?'); await p.getByLabel('Ask Sidekick').press('Enter');
    await p.getByRole('button', { name: 'Apply this step' }).first().waitFor({ timeout: 20000 });
    const n0 = await p.getByRole('button', { name: 'Apply this step' }).count(); assert(n0 >= 2, 'expected step buttons, found ' + n0);
    const recs = async (id, c) => ((await api('GET', '/api/applications/' + id)).json.records[c] || []);
    assert((await recs('onboarding', 'tasks')).length === 0 && (await recs('invoices', 'drafts')).length === 0, 'something was written before any step was applied');
    await p.getByRole('button', { name: 'Apply this step' }).first().click();
    await waitFor('the applied step to be written', async () => (await recs('onboarding', 'tasks')).length >= 1, { timeoutMs: 20000 }); await settled(p, 'nothing more to be written after the one step', { quietMs: 1500 });
    const tasks = await recs('onboarding', 'tasks'), drafts = await recs('invoices', 'drafts');
    assert(tasks.length === 1 && drafts.length === 0, `applying the first step wrote ${tasks.length} task(s) and ${drafts.length} invoice draft(s); expected 1 and 0`);
    assert(/Onboard (Acme|Big Corp)/.test(tasks[0].values.title) && /alex/i.test(String(tasks[0].values.owner)), 'the written record is not the proposed one: ' + JSON.stringify(tasks[0].values));
    assert(/\(\)|Sidekick follow-up/.test(tasks[0].updated_by), 'who wrote it is not recorded as the person via Sidekick: ' + tasks[0].updated_by);
    return `step buttons: ${n0}; wrote ${JSON.stringify(tasks[0].values)} by ${tasks[0].updated_by}`;
  });
  await check('an answer from the registered documents shows its file and place', async () => {
    await p.getByLabel('Ask Sidekick').fill('what is our enterprise discount ceiling?'); await p.getByLabel('Ask Sidekick').press('Enter');
    await p.getByText(/pricing-rules\.md/).first().waitFor({ timeout: 20000 });
    await p.evaluate(() => document.querySelectorAll('aside[aria-label="Sidekick"] details:not([open])').forEach((d) => d.setAttribute('open', '')));
    const t = await p.locator('aside[aria-label="Sidekick"]').innerText(); assert(/17 percent/.test(t), t.slice(0, 300)); return 'cited';
  });
  await check('an answer from the documents says what kind of result it is: quoted evidence, never a verified result', async () => {
    const t = await p.locator('aside[aria-label="Sidekick"]').innerText(); assert(/Quoted from your documents/.test(t), 'no evidence label: ' + t.slice(0, 300));
    assert(!/\bverified\b/i.test(t.replace(/not verified/gi, '')), 'the word verified appears outside "not verified"'); return 'labelled';
  });
  await check('no source is allowed to a newly connected agent by default, and the Agents screen offers the person that choice', async () => {
    const ag = await api('POST', '/api/local-agents', { name: 'width test agent', grants: ['projects.read', 'sources.read', 'knowledge.read'], days: 1, client: 'generic' }); assert(ag.status === 200, JSON.stringify(ag.json).slice(0, 200));
    const list = (await api('GET', `/api/local-agents/${ag.json.agent_id || ag.json.id || ag.json.agent?.id}/sources`)); assert(list.status === 200 && list.json.sources.every((x) => x.allowed === false), 'sources not all unauthorized by default: ' + JSON.stringify(list.json).slice(0, 200));
    await p.locator('a,button').filter({ hasText: /Connections/ }).first().click(); await p.getByRole('button', { name: 'Agents', exact: true }).click();
    await waitFor('the per-agent document choice', async () => /Documents this agent may read/.test(await p.locator('main, .content').first().innerText()), { timeoutMs: 20000 }); await settled(p, 'the Agents screen', { quietMs: 800 });
    const body = await p.locator('main, .content').first().innerText(); assert(/Documents this agent may read/.test(body), 'no per-agent source choice on the Agents screen: ' + body.slice(0, 300)); return 'offered, none by default';
  });
  // ── a 400 px window: no horizontal scroll and nothing wider than the window, on every screen of this release ──
  const overflow0 = async (label) => { const r = await p.evaluate(() => { const vw = document.documentElement.clientWidth; const bad = []; for (const e of document.querySelectorAll('body *')) { const b = e.getBoundingClientRect(); if (b.width > 0 && (b.right > vw + 1)) { const cs = getComputedStyle(e); let a = e.parentElement, clipped = false; while (a && a !== document.body) { const ac = getComputedStyle(a); if (['hidden', 'auto', 'scroll', 'clip'].includes(ac.overflowX) && a.getBoundingClientRect().right <= vw + 1) { clipped = true; break; } a = a.parentElement; } if (!clipped && cs.position !== 'fixed') bad.push(e.tagName + '.' + String(e.className).slice(0, 30)); } } return { sw: document.documentElement.scrollWidth, vw, bad: bad.slice(0, 5) }; });
    assert(r.sw <= r.vw + 1, `${label}: page scrolls horizontally (${r.sw} > ${r.vw})`); assert(r.bad.length === 0, `${label}: wider than the window: ${r.bad.join(', ')}`); return `${r.sw} <= ${r.vw}`; };
  // navigate at a normal width (the navigation is not reachable by click when narrow), then shrink and measure, then restore
  const narrow = async (label, nav) => { await p.setViewportSize({ width: 1280, height: 900 }); await nav(); await p.setViewportSize({ width: 400, height: 800 }); await waitFor('the window to be 400 px wide', () => p.evaluate(() => window.innerWidth === 400)); await settled(p, label + ' at 400 px', { quietMs: 400 }); try { return await overflow0(label); } finally { await p.setViewportSize({ width: 1280, height: 900 }); await settled(p, 'the wide layout again', { quietMs: 200 }); } };
  for (const t of tabs) await check(`at 400 px wide, "${t}" does not scroll sideways`, async () => narrow(t, async () => { await open(t); await settled(p, 'the screen "' + t + '"', { quietMs: 300 }); }));
  await check('at 400 px wide, the Agents screen does not scroll sideways', async () => narrow('Agents', async () => { await p.locator('a,button').filter({ hasText: /Connections/ }).first().click(); await p.getByRole('button', { name: 'Agents', exact: true }).click(); await settled(p, 'the Agents screen', { quietMs: 600 }); }));
  await check('at 400 px wide, the Sidekick panel with an answer does not scroll sideways', async () => narrow('Sidekick', async () => { await open('What Sidekick knows'); await p.getByLabel('Ask Sidekick').fill('what is our enterprise discount ceiling?'); await p.getByLabel('Ask Sidekick').press('Enter'); await p.getByText(/pricing-rules\.md/).first().waitFor({ timeout: 20000 }); await settled(p, 'the Sidekick answer', { quietMs: 500 }); }));
  await check('the model-address screen says nothing leaves this computer, and no key is ever asked for', async () => {
    await open('Where your words may go'); const t = await p.locator('.ctx-panel').innerText(); assert(/Nothing leaves this computer/i.test(t), t.slice(0, 200)); assert(!/password/i.test(t) || /name, not the key|variable/i.test(t), 'a key field without the name-only wording'); return 'local only';
  });
  await check('the whole session produced no failed request and no console error', async () => { assert(failed.length === 0, failed.join('; ')); assert(consoleErrors.length === 0, consoleErrors.join('; ')); return 'clean'; });
} catch (e) { results.push({ name: 'harness', status: 'FAIL', detail: String(e && e.stack || e).slice(0, 600), ms: 0 }); console.log('FAIL  harness | ' + String(e).slice(0, 300)); }
finally {
  try { await browser.close(); } catch { }
  try { proc.stdin.end(); } catch { }
  if (!(await exited(proc, { timeoutMs: 20000 }))) { try { proc.kill(); } catch { } }
  const bad = results.filter((r) => r.status === 'FAIL').length;
  fs.writeFileSync(outFile, JSON.stringify({ platform: os.platform() + ' ' + os.arch(), node: process.version, ms: Date.now() - t00, pass: results.filter((r) => r.status === 'PASS').length, fail: bad, results }, null, 1));
  console.log(`\nYOUR CONTEXT UI: ${results.filter((r) => r.status === 'PASS').length}/${results.length} passed`);
  process.exit(bad ? 1 : 0);
}
