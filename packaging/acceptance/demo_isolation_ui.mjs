// A real-browser sweep of the Projects UI against a running sidecar: every screen, tab and sub-section reachable from the app's navigation, the Sidekick panel with
// questions, the Dashboards list and the About page, with the text a person can see (innerText) and every aria-label, title, alt and placeholder collected and
// judged against the demo-isolation sentinels (packaging/acceptance/demo_isolation.py exports them).
//
//   node demo_isolation_ui.mjs <config.json>
//   config: { base, token, label, expectSample, sentinels: {whole, tokens, names, scripts, entities, providers}, catalogue: [{name, used_for}], questions: [..],
//             shots: "<dir>"|"", out: "<result.json>" }
//   needs playwright resolvable from $PW_ROOT (a directory with node_modules) and Chromium installed for Playwright.
//
// The session is the one the driver already holds: its token is put in sessionStorage before the page loads, which is how the app's own shim resumes a session.
// On a REAL installation (expectSample false) the page must show no sentinel and no sample or demo wording of its own; on the hosted demo's provider (expectSample true,
// the negative control) it MUST show them on the screens that carry its content, by more than the project name in the top bar, or the sweep itself is broken. Also
// checked: what the page shows while GET /api/projects is still pending and when it fails (the bundled UI treats a project whose `sample` flag is not exactly false as a
// demo project).
//
// A screen is collected only after it is PROVEN reached (the control says it is current, the view shows its own heading or panel) and has settled (no request of the
// page in flight, nothing says it is loading, the text unchanged over three looks). A step that cannot be proven is a problem, never skipped quietly. There is no
// fixed pause: every wait is for a condition, with a deadline.
//
// The one exemption: a card of the shipped connector catalogue (what this build CAN connect) names apps the demo shows too. It is left out of the judged text only when
// the whole card is exactly the guide's name and description plus "Not connected" (config.catalogue comes from the connector package, never from the app). The sweep
// then proves the exemption is that narrow, by serving a made-up card on this same screen and requiring it to be caught.
import { createRequire } from 'node:module';
import fs from 'node:fs'; import path from 'node:path';
const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
let pw; try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
const { chromium } = pw;
const cfg = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const S = cfg.sentinels;
const CATALOGUE = cfg.catalogue || [];

// Floors, below what the sweep reaches today: a sweep that quietly reaches less fails.
const MIN_SCREENS = { real: 80, demo: 68 };   // the pinned UI reaches 82 on a real installation and 73 on the hosted demo
const MIN_RESPONSES = { real: 70, demo: 55 };   // answers of the app's own API the browser received during the sweep (the pinned UI asks 81, and the hosted demo 65, times)
// the hosted demo (negative control): these screens carry its content, and each must show it beyond what every screen shows (the project name in the top bar)
const CONTROL_SCREENS = ['Today', 'Work > Missions > All', 'Work > Summary', 'Work > Attention', 'Work > Discovery > Findings', 'Work > first mission', 'Activity > All',
  'Connections > Data sources > Connected', 'Connections > Deployment health', 'Dashboards > Portfolio health', 'Dashboards > Knowledge and data quality'];
const CONTROL = { perScreen: 3, contentScreens: 35, distinct: 150, scripts: 3 };
const CHROME_SCREEN = 'Settings > General > Members';

const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const tokenRe = S.tokens.length ? new RegExp('(?<![0-9a-z_.])(?:' + [...S.tokens].sort((a, b) => b.length - a.length).map(esc).join('|') + ')(?![0-9a-z_])', 'g') : null;
const own = [/\bsample\b/i, /\bdemo\b/i, /\billustrative\b/i, /\bfixture\b/i, /\bAcme\b/, /\bSarah Chen\b/, /\bfake[- ]/i, /\bplaceholder customer\b/i, /\bsimulat/i, /\bnever mutated\b/i, /\bmock(?:ed)?\b/i];
const multiword = S.entities.filter((e) => /\s/.test(e));
const appNames = (S.providers || []).map((n) => [n, new RegExp('(?<![a-z0-9])' + esc(n) + '(?![a-z0-9])')]);

function judge(text) {
  const low = text.toLowerCase(); const hits = [];
  for (const w of S.whole) if (low.includes(w)) hits.push('string:' + w.slice(0, 80));
  for (const w of S.scripts) if (low.includes(w)) hits.push('script:' + w.slice(0, 60));
  for (const w of S.names) if (low.includes(w)) hits.push('name:' + w);
  for (const w of multiword) if (low.includes(w)) hits.push('entity:' + w);
  for (const [n, re] of appNames) if (re.test(low)) hits.push('app:' + n);
  if (tokenRe) { tokenRe.lastIndex = 0; const seen = new Set(); let m; while ((m = tokenRe.exec(low))) seen.add(m[0]); for (const t of seen) hits.push('token:' + t); }
  return [...new Set(hits)];
}
const ownWords = (text) => own.filter((r) => r.test(text)).map((r) => 'wording:' + r.source);
// The one feature whose own name says "sample": Automations > Workflows offers "Run with sample data", a run on the synthetic records (addresses under
// reserved example domains) inside the person's OWN connected apps, and says so beside a template that cannot run yet (Projects UI v0.5.13, v0.5.14).
// Only these phrases, only on the Automations screens, are left out before the wording is judged: "sample" anywhere else there, or on any other screen,
// is still a finding.
const FEATURE_PHRASES = [/"?run with sample data"?/gi, /\bthe sample records in (?:those apps|that app|them)\b/gi];
const featureWordsOut = (label, text) => (/^Automations\b/.test(label) ? FEATURE_PHRASES.reduce((t, r) => t.replace(r, ' '), text) : text);

// Findings in the pinned UI bundle that the backend cannot prevent (the UI is a separate repository; see docs/FUNCTIONAL_GATE.md). Each is {screen, hit}: the screen's label and the
// hit the sweep reports there. They are REPORTED (result.knownUiFindings), never silently passed, and a new one fails the sweep. When the UI no longer shows one, the sweep says so.
const KNOWN = cfg.knownUi || [];
const isKnown = (label, hit) => KNOWN.some((k) => k.screen === label && hit === k.hit);
const typed = (cfg.questions || []).map((q) => q.toLowerCase());
const screens = []; const problems = []; const notes = [];
let shotN = 0; let responses = 0; let exemptCards = 0; let control = null;
let browser; try { browser = await chromium.launch(); } catch (e) { console.log('NO-BROWSER ' + String(e).slice(0, 200)); process.exit(3); }
const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
await ctx.addInitScript((t) => { try { sessionStorage.setItem('agentic_os.session', t); } catch { } }, cfg.token);
const pageErrors = [];
const flights = new WeakMap();                           // page -> the API requests it is still waiting for
const apiPath = (url) => { try { return new URL(url).pathname.startsWith('/api/'); } catch { return false; } };
ctx.on('response', (r) => { if (apiPath(r.url())) responses += 1; });
// Sizes this installation measured: Settings > General > Retention lists what the app keeps here with its size on this disk, and a size can be any
// number, the demo's ones included (run 51226859646: "391 bytes" against the demo's "391 indexed"). Every "bytes" count the app's own settings
// routes report is recorded; on screen, a size is left out of the judged text only when it is exactly one of these counts written the way the UI
// writes sizes (bytesWords in Projects UI). Any other number on that screen is still judged.
const measured = new Set();
const sizeWords = (n) => { if (n < 1000) return n + ' byte' + (n === 1 ? '' : 's'); const u = ['KB', 'MB', 'GB', 'TB']; let v = n / 1000, i = 0; while (v >= 1000 && i < u.length - 1) { v /= 1000; i += 1; } return (v >= 10 ? Math.round(v) : Math.round(v * 10) / 10) + ' ' + u[i]; };
const countsOf = (o, out) => { if (Array.isArray(o)) o.forEach((x) => countsOf(x, out)); else if (o && typeof o === 'object') for (const [k, v] of Object.entries(o)) { if (k === 'bytes' && Number.isInteger(v) && v >= 0) out.add(sizeWords(v)); else countsOf(v, out); } };
ctx.on('response', async (r) => { try { if (/\/api\/desktop\/settings(?:\/clear)?$/.test(new URL(r.url()).pathname) && r.ok()) countsOf(await r.json(), measured); } catch { } });
const sizesOut = (text) => { let t = text; for (const w of measured) t = t.split(new RegExp('(?<![0-9.])' + esc(w) + '(?![a-z0-9])', 'gi')).join(' '); return t; };
async function newPage() {
  const page = await ctx.newPage();
  const waiting = new Set(); flights.set(page, waiting);
  page.on('request', (r) => { if (apiPath(r.url())) waiting.add(r); });
  page.on('requestfinished', (r) => waiting.delete(r)); page.on('requestfailed', (r) => waiting.delete(r));
  page.on('pageerror', (e) => pageErrors.push(String(e).slice(0, 200)));
  return page;
}
const p = await newPage();

const nap = (ms) => new Promise((r) => setTimeout(r, ms));           // the interval between two looks, never a wait for a result
// until(condition): true as soon as it holds; false at the deadline
async function until(condition, limit = 15000, every = 100) {
  const end = Date.now() + limit;
  for (;;) {
    if (await condition().catch(() => false)) return true;
    if (Date.now() > end) return false;
    await nap(every);
  }
}
// settled: nothing in flight, nothing says it is loading, and the visible text is the same over three looks
async function settled(label, { page = p, loadingExpected = false, ignoreInFlight = false } = {}) {
  let last = null, same = 0;
  const ok = await until(async () => {
    const now = await page.evaluate(() => ({ text: document.body ? document.body.innerText : '',
      loading: [...document.querySelectorAll('.placeholder, [role=status]')].some((e) => /Loading|Opening|Refreshing/.test(e.innerText || '')) }));
    const quiet = (ignoreInFlight || flights.get(page).size === 0) && (loadingExpected || !now.loading) && now.text.trim() !== '' && now.text === last;
    same = quiet ? same + 1 : 0; last = now.text;
    return same >= 3;
  }, 25000, 120);
  if (!ok) problems.push(label + ': did not settle within 25 s (still loading, or still changing)');
  return ok;
}

// what the person can see. With `exempt`, the cards that are EXACTLY a shipped guide, not connected, are hidden while the text is read, and then restored.
async function visible(page, exempt = true) {
  return await page.evaluate((cards) => {
    // what a person can unfold is read too (Connections > Apps folds the connect-only connectors since Projects UI v0.5.12): every closed <details>
    // is opened while the text is read, and closed again after
    const folded = [...document.querySelectorAll('details:not([open])')];
    folded.forEach((d) => { d.open = true; });
    const flat = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const guide = new Map(cards.map((c) => [flat(c.name), flat(c.used_for)]));
    const lines = (e) => (e.innerText || '').split('\n').map(flat).filter(Boolean);
    const only = (e, allowed) => lines(e).every((l) => allowed.includes(l));
    const hide = [];
    for (const e of document.querySelectorAll('.appcard')) {                       // Connections > Apps
      const name = flat(e.querySelector('.nm') && e.querySelector('.nm').innerText), about = flat(e.querySelector('.uf') && e.querySelector('.uf').innerText);
      if (guide.has(name) && guide.get(name) === about && lines(e).includes('not connected') && only(e, [name[0], name, about, 'not connected', 'connect'])) hide.push(e);
    }
    for (const e of document.querySelectorAll('section.content .row')) {           // Connections > Apps > Health
      const name = flat(e.querySelector('.t') && e.querySelector('.t').innerText);
      if (guide.has(name) && lines(e).includes('not connected') && lines(e).includes('not yet verified') && only(e, [name, 'not yet verified', 'not connected'])) hide.push(e);
    }
    for (const e of document.querySelectorAll('section.content .pill')) {          // Summary > Connected apps
      const text = flat(e.innerText);
      if ([...guide.keys()].some((n) => text === n + ' · not connected')) hide.push(e);
    }
    const shown = cards.length && hide.length ? hide : [];
    const before = shown.map((e) => e.style.display);
    for (const e of shown) { e.style.display = 'none'; e.setAttribute('data-demoiso-exempt', ''); }
    const aria = [];
    for (const e of document.querySelectorAll('[aria-label],[title],[alt],[placeholder]')) {
      if (e.closest('[data-demoiso-exempt]')) continue;
      for (const a of ['aria-label', 'title', 'alt', 'placeholder']) { const v = e.getAttribute(a); if (v) aria.push(v); }
    }
    const chips = [...document.querySelectorAll('.chip,.badge,.demoflag,.pill,[class*="sample"],[class*="demo"]')].map((e) => (e.innerText || '').trim()).filter(Boolean);
    const text = document.body.innerText;
    shown.forEach((e, i) => { e.style.display = before[i]; e.removeAttribute('data-demoiso-exempt'); });
    folded.forEach((d) => { d.open = false; });
    return { text, aria, chips, exempt: shown.length };
  }, exempt ? CATALOGUE : []);
}
async function read(label, page = p, exempt = true) {
  const v = await visible(page, exempt);
  let all = v.text + '\n' + v.aria.join('\n');
  for (const q of typed) all = all.split(new RegExp(esc(q), 'ig')).join(' ');       // the person's own typed question is theirs, not the app's
  all = sizesOut(all);                                                                // a size this installation measured is its own (see `measured`)
  return { label, chars: v.text.length, chips: [...new Set(v.chips)].slice(0, 20), sentinels: judge(all), wording: ownWords(featureWordsOut(label, all)), exemptCards: v.exempt };
}
async function collect(label, page = p) {
  if (process.env.DEMOISO_TRACE) console.error(new Date().toISOString().slice(11, 23) + ' ' + label);
  if (screens.some((s) => s.label === label)) problems.push(label + ': collected twice (two different screens must not share a name)');
  const rec = await read(label, page, !cfg.expectSample);
  exemptCards += rec.exemptCards;
  screens.push(rec);
  return rec;
}
// press a control and PROVE the screen it names was reached; only then is it collected under that name
async function reach(label, control_, proof) {
  try { await control_.click({ timeout: 8000 }); }
  catch (e) { problems.push(label + ': not reached, the control could not be pressed: ' + String(e).split('\n')[0].slice(0, 160)); return false; }
  if (!(await until(proof, 10000))) { problems.push(label + ': not reached, the screen did not show itself as current'); return false; }
  if (!(await settled(label))) return false;
  if (!(await proof().catch(() => false))) { problems.push(label + ': not reached, the screen did not stay current'); return false; }
  return true;
}
const attr = (loc, name, want) => async () => (await loc.getAttribute(name, { timeout: 1000 })) === want;
const navBtn = (name) => p.locator('nav[aria-label="Primary"] button, nav[aria-label="Settings"] button').filter({ hasText: new RegExp('^\\s*[^A-Za-z]*' + esc(name) + '(?![A-Za-z])') }).first();
const subBtn = (name) => p.locator('.subnav button').filter({ hasText: new RegExp('^\\s*' + esc(name) + '\\s*$') }).first();
const tabNames = async () => (await p.locator('section.content [role=tab]').allInnerTexts()).map((t) => t.trim()).filter(Boolean);
async function tabs(prefix) {
  for (const t of await tabNames()) {
    const tab = p.locator('section.content').getByRole('tab', { name: t, exact: true }).first();
    if (await reach(prefix + ' > ' + t, tab, attr(tab, 'aria-selected', 'true'))) await collect(prefix + ' > ' + t);
  }
}

try {
  // 1. while GET /api/projects is pending, and when it fails: the UI keys its demo content on `sample !== false`
  const hold = await newPage();
  let release; const gate = new Promise((r) => { release = r; }); let held = false;
  await hold.route('**/api/projects', async (route) => { held = true; await gate; await route.continue(); });
  await hold.goto(cfg.base + '/');
  if (!(await until(async () => held && (await hold.locator('#root *, header.topbar, .rail').count()) > 0))) problems.push('while the project list is pending: not reached, the app never asked for the list or drew nothing');
  else if (await settled('while the project list is pending', { page: hold, loadingExpected: true, ignoreInFlight: true })) await collect('while the project list is pending', hold);
  release(); await hold.close();
  const bad = await newPage(); let refused = 0;
  await bad.route('**/api/projects', (route) => { refused += 1; return route.fulfill({ status: 503, contentType: 'application/json', body: '{"detail":"unavailable"}' }); });
  await bad.goto(cfg.base + '/');
  if (!(await until(async () => refused > 0))) problems.push('when the project list fails (503): not reached, the app never asked for the list');
  else if (await settled('when the project list fails (503)', { page: bad, loadingExpected: true })) await collect('when the project list fails (503)', bad);
  await bad.close();

  // 2. the app
  await p.goto(cfg.base + '/');
  if (!(await until(async () => (await p.locator('nav[aria-label="Primary"] button').count()) >= 3, 20000))) throw new Error('the app never drew its navigation');
  await settled('the first screen');
  const projects = await p.evaluate(async () => { const r = await fetch('/api/projects'); return r.json(); });
  notes.push('projects: ' + JSON.stringify(projects.map((x) => ({ id: x.id, sample: x.sample }))));
  // the top bar: "Healthy" (or "checked, OK") only when the app's own health says ok (which on a real installation needs a check that ran and passed)
  const bar = await p.locator('header.topbar').first().innerText({ timeout: 8000 });
  const real = projects.filter((x) => x.sample === false);
  if (real.length && real.every((x) => x.health !== 'ok') && /\bHealthy\b|checked, OK/i.test(bar)) problems.push('the top bar says Healthy while the project health is ' + real.map((x) => x.health).join(','));
  notes.push('top bar: ' + bar.replace(/\s+/g, ' ').trim().slice(0, 80));
  const primary = await p.locator('nav[aria-label="Primary"] button, nav[aria-label="Settings"] button').allInnerTexts();
  const names = primary.map((t) => t.split('\n').map((x) => x.replace(/^[^A-Za-z]*/, '').trim()).find(Boolean)).filter(Boolean);
  notes.push('navigation: ' + names.join(', '));
  for (const n of names) {
    if (!(await reach(n, navBtn(n), attr(navBtn(n), 'aria-current', 'page')))) continue;
    await collect(n);
    const subs = (await p.locator('.subnav button').allInnerTexts()).map((t) => t.trim()).filter(Boolean);
    if (!subs.length) { await tabs(n); continue; }
    for (const sub of subs) {
      if (!(await reach(n + ' > ' + sub, subBtn(sub), attr(subBtn(sub), 'aria-current', 'page')))) continue;
      await collect(n + ' > ' + sub);
      await tabs(n + ' > ' + sub);
    }
  }
  // a detail view is a screen too: the first mission, where this installation has one (where it has none, the list must SAY so)
  if (await reach('Work', navBtn('Work'), attr(navBtn('Work'), 'aria-current', 'page')) && await reach('Work > Missions', subBtn('Missions'), attr(subBtn('Missions'), 'aria-current', 'page'))) {
    const rows = p.locator('section.content .card .bd > .row');
    if (await rows.count()) {
      if (await reach('Work > first mission', rows.first(), async () => (await p.getByRole('button', { name: /Back to missions/ }).count()) === 1)) await collect('Work > first mission');
    } else if (/No missions in this state/.test(await p.locator('section.content').first().innerText())) notes.push('no mission here to open: the list says so');
    else problems.push('Work > first mission: the list shows no mission and does not say it has none');
  }
  // Dashboards (the top bar) and each one the app lists
  const dashButton = p.getByRole('button', { name: 'Dashboards', exact: true }).first();
  if (await reach('Dashboards', dashButton, attr(dashButton, 'aria-current', 'page'))) {
    await collect('Dashboards');
    const titles = await p.evaluate(async () => { const r = await fetch('/api/dashboards'); if (!r.ok) throw new Error('dashboards ' + r.status); return ((await r.json()).dashboards || []).map((d) => d.title); });
    notes.push('dashboards: ' + titles.join(', '));
    for (const t of titles) {                      // the picker only: Save view, Customize and the like change things and are never pressed
      const tab = p.locator('section.content').getByRole('tab', { name: t, exact: true }).first();
      const label = 'Dashboards > ' + t;
      if (await reach(label, tab, async () => (await tab.getAttribute('aria-selected', { timeout: 1000 })) === 'true' && (await p.locator('section.content h1').first().innerText({ timeout: 1000 })).trim() === t)) await collect(label);
    }
  }
  // the Sidekick panel: the questions, in the panel; each is collected once its OWN answer is drawn
  if (await reach('Today', navBtn('Today'), attr(navBtn('Today'), 'aria-current', 'page'))) {
    const ask = p.getByLabel('Ask Sidekick').first();
    for (const q of cfg.questions) {
      const label = 'Sidekick: ' + q;
      const answered = () => p.evaluate((question) => {
        const all = [...document.querySelectorAll('aside.sk.open .msg')];
        const at = all.map((m) => m.classList.contains('you') && (m.innerText || '').trim() === question).lastIndexOf(true);
        const after = at < 0 ? [] : all.slice(at + 1).filter((m) => m.classList.contains('sk') && (m.innerText || '').trim() !== '');
        return after.length > 0 && !/Still working/i.test(after[after.length - 1].innerText);
      }, q);
      try { await ask.fill(q, { timeout: 8000 }); await ask.press('Enter', { timeout: 8000 }); }
      catch (e) { problems.push(label + ': not reached, the question could not be asked: ' + String(e).split('\n')[0].slice(0, 160)); continue; }
      if (!(await until(answered, 30000))) { problems.push(label + ': not reached, no answer was drawn in the panel'); continue; }
      if (await settled(label)) await collect(label);
    }
  }
  // About (a static page of the app)
  const about = await newPage(); const answer = await about.goto(cfg.base + '/about/');
  if (!answer || !answer.ok() || !(await until(async () => (await about.locator('h1').count()) > 0))) problems.push('About: not reached' + (answer ? ' (' + answer.status() + ')' : ''));
  else if (await settled('About', { page: about })) await collect('About', about);
  await about.close();

  // 3. the exemption is as narrow as it says: on the screen that lists the catalogue, a card that is NOT the shipped one must be caught
  if (!cfg.expectSample) {
    const named = CATALOGUE.map((c) => c.name).find((n) => appNames.some(([a]) => a === n.toLowerCase())) || 'HubSpot';
    const lie = { provider: 'made_up', display_name: named, used_for: 'Made up for the exemption control.', state: 'NOT_CONNECTED', health: 'mut', verified: '', capabilities: [],
      setup_url: '', manual_steps: [], required_scopes: [], credential_fields: [], source_runtime: 'connector', source_refs: [] };
    const t = await newPage(); let served = 0;
    await t.route('**/api/projects/*/apps', async (route) => { const r = await route.fetch(); const rows = await r.json(); served += 1; return route.fulfill({ response: r, json: [...(Array.isArray(rows) ? rows : []), lie] }); });
    await t.goto(cfg.base + '/');
    const press = async (loc, proof) => { await loc.click({ timeout: 8000 }); if (!(await until(proof))) throw new Error('not current'); await settled('the exemption control', { page: t }); };
    try {
      await until(async () => (await t.locator('nav[aria-label="Primary"] button').count()) >= 3, 20000);
      const conn = t.locator('nav[aria-label="Primary"] button, nav[aria-label="Settings"] button').filter({ hasText: /Connections/ }).first();
      await press(conn, attr(conn, 'aria-current', 'page'));
      const apps = t.locator('.subnav button').filter({ hasText: /^\s*Apps\s*$/ }).first();
      if (await apps.count()) await press(apps, attr(apps, 'aria-current', 'page'));
      const available = t.locator('section.content').getByRole('tab', { name: 'Available', exact: true }).first();
      await press(available, attr(available, 'aria-selected', 'true'));
      const drawn = await until(async () => (await t.locator('.appcard', { hasText: 'Made up for the exemption control.' }).count()) === 1);
      const rec = await read('exemption control', t, true);
      const caught = rec.sentinels.includes('app:' + named.toLowerCase());
      control = { name: named, served, drawn, caught, exemptCards: rec.exemptCards };
      if (!drawn) problems.push('exemption control: the made-up card was never drawn, so nothing was shown about the exemption');
      else if (!caught) problems.push('exemption control: a made-up card naming ' + named + ' was not caught');
    } catch (e) { problems.push('exemption control: could not be run: ' + String(e).split('\n')[0].slice(0, 200)); }
    await t.close();
  }
} catch (e) { problems.push('the sweep stopped: ' + String(e && e.stack || e).slice(0, 600)); }
const answeredInSweep = responses;
// screenshots of the top-level screens, after the judging (a screenshot is slow on a loaded machine and must not slow or alter the sweep)
if (cfg.shots) {
  try {
    fs.mkdirSync(cfg.shots, { recursive: true });
    const shot = async (label) => { try { await p.screenshot({ path: path.join(cfg.shots, String(++shotN).padStart(2, '0') + '-' + label.replace(/[^A-Za-z0-9]+/g, '-').replace(/^-|-$/g, '') + '.png'), timeout: 30000 }); } catch { notes.push('no screenshot of ' + label); } };
    await p.goto(cfg.base + '/'); await settled('screenshot: start');
    const pictured = problems.length;                 // a screenshot is not evidence of isolation: what fails here is a note
    for (const n of ['Today', 'Approvals', 'Applications', 'Your context', 'Work', 'Activity', 'Automations', 'Connections', 'Settings']) { try { await navBtn(n).click({ timeout: 8000 }); await settled('screenshot: ' + n); await shot(n); } catch { notes.push('no screenshot of ' + n); } }
    try { await p.getByRole('button', { name: 'Dashboards', exact: true }).first().click({ timeout: 8000 }); await settled('screenshot: Dashboards'); await shot('Dashboards'); } catch { notes.push('no screenshot of Dashboards'); }
    try { const ask = p.getByLabel('Ask Sidekick').first(); await ask.fill(cfg.questions[0], { timeout: 8000 }); await ask.press('Enter'); await until(async () => (await p.locator('aside.sk.open .msg.sk').count()) > 0); await shot('Sidekick'); } catch { notes.push('no screenshot of Sidekick'); }
    notes.push(...problems.splice(pictured));
  } catch (e) { notes.push('screenshots stopped: ' + String(e).slice(0, 120)); }
}
await browser.close();

const known = [], seenKnown = new Set();
for (const s of screens) {
  for (const h of [...s.sentinels, ...s.wording]) if (isKnown(s.label, h)) { known.push({ screen: s.label, hit: h }); seenKnown.add(s.label + '\u0000' + h); }
  s.sentinels = s.sentinels.filter((h) => !isKnown(s.label, h)); s.wording = s.wording.filter((h) => !isKnown(s.label, h));
}
const sentinelScreens = screens.filter((s) => s.sentinels.length);
const wordingScreens = screens.filter((s) => s.wording.length);
const sampleChips = screens.filter((s) => s.chips.some((c) => /^sample$/i.test(c) || /demo/i.test(c)));
const result = { label: cfg.label, knownUiFindings: known, knownUiFindingsGone: cfg.expectSample ? [] : KNOWN.filter((k) => !seenKnown.has(k.screen + '\u0000' + k.hit)), expectSample: !!cfg.expectSample, screens: screens.length, responses: answeredInSweep, exemptCards, exemptionControl: control, notes, pageErrors, sentinelScreens: sentinelScreens.map((s) => ({ label: s.label, hits: s.sentinels.slice(0, 12) })),
  wordingScreens: wordingScreens.map((s) => ({ label: s.label, wording: s.wording })), sampleChipScreens: sampleChips.map((s) => s.label), problems, all: screens };
if (cfg.expectSample) {
  // the negative control: the demo's content must be found WHERE it is, not merely its project name on every screen
  const chrome = new Set((screens.find((s) => s.label === CHROME_SCREEN) || { sentinels: [] }).sentinels);
  const content = (s) => s.sentinels.filter((h) => !chrome.has(h));
  if (!screens.some((s) => s.label === CHROME_SCREEN)) problems.push('negative control: ' + CHROME_SCREEN + ' (the baseline for what every screen shows) was not reached');
  const per = {};
  for (const label of CONTROL_SCREENS) {
    const s = screens.find((x) => x.label === label); per[label] = s ? content(s).length : null;
    if (!s) problems.push('negative control: ' + label + ' was not reached');
    else if (content(s).length < CONTROL.perScreen) problems.push('negative control: ' + label + ' shows ' + content(s).length + ' of the demo\'s own content, expected at least ' + CONTROL.perScreen);
  }
  const rich = screens.filter((s) => content(s).length >= CONTROL.perScreen).length;
  const distinct = new Set(screens.flatMap((s) => s.sentinels));
  const scripts = [...distinct].filter((h) => h.startsWith('script:')).length;
  const apps = [...distinct].filter((h) => h.startsWith('app:')).length;
  result.negativeControl = { chromeHits: chrome.size, perScreen: per, contentScreens: rich, distinctSentinels: distinct.size, scriptedReplies: scripts, appNames: apps, wordingScreens: wordingScreens.length, sampleChipScreens: sampleChips.length };
  if (rich < CONTROL.contentScreens) problems.push('negative control: only ' + rich + ' screens showed the demo\'s own content, expected at least ' + CONTROL.contentScreens);
  if (distinct.size < CONTROL.distinct) problems.push('negative control: only ' + distinct.size + ' different sentinels were found, expected at least ' + CONTROL.distinct);
  if (scripts < CONTROL.scripts) problems.push('negative control: only ' + scripts + ' scripted replies were found in the Sidekick panel, expected at least ' + CONTROL.scripts);
  if (!apps) problems.push('negative control: no app name was caught: the app-name rule is not working in the browser');
  if (!wordingScreens.length) problems.push('negative control: the wording rule found nothing');
  if (!sampleChips.length) problems.push('negative control: no Sample chip was found');
} else {
  for (const s of sentinelScreens) result.problems.push(s.label + ': sentinel ' + s.sentinels.slice(0, 5).join(', '));
  for (const s of wordingScreens) result.problems.push(s.label + ': ' + s.wording.join(', '));
  for (const l of sampleChips.map((s) => s.label)) result.problems.push(l + ': a Sample chip on a real installation');
}
const floor = cfg.expectSample ? MIN_SCREENS.demo : MIN_SCREENS.real;
if (screens.length < floor) result.problems.push('only ' + screens.length + ' screens were reached, expected at least ' + floor);
const minAnswers = cfg.expectSample ? MIN_RESPONSES.demo : MIN_RESPONSES.real;
if (answeredInSweep < minAnswers) result.problems.push('only ' + answeredInSweep + ' answers of the app\'s API reached the browser, expected at least ' + minAnswers);
fs.writeFileSync(cfg.out, JSON.stringify(result, null, 1));
console.log(JSON.stringify({ label: result.label, screens: result.screens, responses: result.responses, sentinelScreens: result.sentinelScreens.length, wordingScreens: result.wordingScreens.length, problems: result.problems }));
process.exit(result.problems.length ? 1 : 0);
