// A real-browser sweep of the Projects UI against a running sidecar: every screen, tab and sub-section reachable from the app's navigation, the Sidekick panel with
// questions, the Dashboards list, the project switcher and the About page, with the text a person can see (innerText) and every aria-label, title, alt and
// placeholder collected and judged against the demo-isolation sentinels (packaging/acceptance/demo_isolation.py exports them).
//
//   node demo_isolation_ui.mjs <config.json>
//   config: { base, token, label, expectSample, sentinels: {whole, tokens, names, scripts, entities}, questions: [..], shots: "<dir>"|"", out: "<result.json>" }
//   needs playwright resolvable from $PW_ROOT (a directory with node_modules) and Chromium installed for Playwright.
//
// The session is the one the driver already holds: its token is put in sessionStorage before the page loads, which is how the app's own shim resumes a session.
// On a REAL installation (expectSample false) the page must show no sentinel and no sample or demo wording of its own; on the hosted demo's provider (expectSample true,
// the negative control) it MUST show sentinels, or the sweep itself is broken. Also checked: what the page shows while GET /api/projects is still pending and when it fails
// (the bundled UI treats a project whose `sample` flag is not exactly false as a demo project).
import { createRequire } from 'node:module';
import fs from 'node:fs'; import path from 'node:path';
const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
let pw; try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
let browserLaunchFailed = false;
const { chromium } = pw;
const cfg = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const S = cfg.sentinels;
const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const tokenRe = S.tokens.length ? new RegExp('(?<![0-9a-z_.])(?:' + [...S.tokens].sort((a, b) => b.length - a.length).map(esc).join('|') + ')(?![0-9a-z_])', 'g') : null;
const own = [/\bsample\b/i, /\bdemo\b/i, /\billustrative\b/i, /\bfixture\b/i, /\bAcme\b/, /\bSarah Chen\b/, /\bfake[- ]/i, /\bplaceholder customer\b/i, /\bsimulat/i, /\bnever mutated\b/i, /\bmock(?:ed)?\b/i];
const multiword = S.entities.filter((e) => /\s/.test(e));

function judge(text) {
  const low = text.toLowerCase(); const hits = [];
  for (const w of S.whole) if (low.includes(w)) hits.push('string:' + w.slice(0, 80));
  for (const w of S.scripts) if (low.includes(w)) hits.push('script:' + w.slice(0, 60));
  for (const w of S.names) if (low.includes(w)) hits.push('name:' + w);
  for (const w of multiword) if (low.includes(w)) hits.push('entity:' + w);
  if (tokenRe) { tokenRe.lastIndex = 0; const seen = new Set(); let m; while ((m = tokenRe.exec(low))) seen.add(m[0]); for (const t of seen) hits.push('token:' + t); }
  return [...new Set(hits)];
}
const ownWords = (text) => own.filter((r) => r.test(text)).map((r) => 'wording:' + r.source);

// Findings in the pinned UI bundle that the backend cannot prevent (the UI is a separate repository; see docs/FUNCTIONAL_GATE.md). Each is {screen, hit}: the screen's label and the
// hit the sweep reports there. They are REPORTED (result.knownUiFindings), never silently passed, and a new one fails the sweep. When the UI no longer shows one, the sweep says so.
const KNOWN = cfg.knownUi || [];
const isKnown = (label, hit) => KNOWN.some((k) => k.screen === label && hit === k.hit);
const typed = (cfg.questions || []).map((q) => q.toLowerCase());
const screens = []; const problems = []; const notes = [];
let shotN = 0;
let browser; try { browser = await chromium.launch(); } catch (e) { console.log('NO-BROWSER ' + String(e).slice(0, 200)); process.exit(3); }
const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
await ctx.addInitScript((t) => { try { sessionStorage.setItem('agentic_os.session', t); } catch { } }, cfg.token);
const p = await ctx.newPage();
const pageErrors = []; p.on('pageerror', (e) => pageErrors.push(String(e).slice(0, 200)));

async function visible(page) {
  return await page.evaluate(() => {
    const aria = [];
    for (const e of document.querySelectorAll('[aria-label],[title],[alt],[placeholder]')) for (const a of ['aria-label', 'title', 'alt', 'placeholder']) { const v = e.getAttribute(a); if (v) aria.push(v); }
    const chips = [...document.querySelectorAll('.chip,.badge,.demoflag,.pill,[class*="sample"],[class*="demo"]')].map((e) => (e.innerText || '').trim()).filter(Boolean);
    return { text: document.body.innerText, aria, chips };
  });
}
async function collect(label, page = p) {
  if (process.env.DEMOISO_TRACE) console.error(new Date().toISOString().slice(11, 23) + ' ' + label);
  const v = await visible(page);
  let all = v.text + '\n' + v.aria.join('\n');
  for (const q of typed) all = all.split(new RegExp(esc(q), 'ig')).join(' ');       // the person's own typed question is theirs, not the app's
  const rec = { label, chars: v.text.length, chips: [...new Set(v.chips)].slice(0, 20), sentinels: judge(all), wording: ownWords(all) };
  screens.push(rec);
  return rec;
}
const settle = async (ms = 300) => { await p.waitForLoadState('networkidle', { timeout: 1500 }).catch(() => { }); await p.waitForTimeout(ms); };
const navBtn = (name) => p.locator('nav[aria-label="Primary"] button, nav[aria-label="Settings"] button').filter({ hasText: new RegExp('^\\s*[^A-Za-z]*' + name + '(?![A-Za-z])') }).first();

try {
  // 1. while GET /api/projects is pending, and when it fails: the UI keys its demo content on `sample !== false`
  const hold = await ctx.newPage(); await hold.addInitScript((t) => { try { sessionStorage.setItem('agentic_os.session', t); } catch { } }, cfg.token);
  let release; const gate = new Promise((r) => { release = r; });
  await hold.route('**/api/projects', async (route) => { await gate; await route.continue(); });
  await hold.goto(cfg.base + '/'); await hold.waitForTimeout(1500);
  await collect('while the project list is pending', hold); release(); await hold.close();
  const bad = await ctx.newPage(); await bad.addInitScript((t) => { try { sessionStorage.setItem('agentic_os.session', t); } catch { } }, cfg.token);
  await bad.route('**/api/projects', (route) => route.fulfill({ status: 503, contentType: 'application/json', body: '{"detail":"unavailable"}' }));
  await bad.goto(cfg.base + '/'); await bad.waitForTimeout(1500);
  await collect('when the project list fails (503)', bad); await bad.close();

  // 2. the app
  await p.goto(cfg.base + '/'); await settle(800);
  const projects = await p.evaluate(async () => { const r = await fetch('/api/projects'); return r.json(); });
  const flagged = projects.some((x) => x.sample !== false);
  notes.push('projects: ' + JSON.stringify(projects.map((x) => ({ id: x.id, sample: x.sample }))));
  await collect('Today');
  // the top bar's pill: "Healthy" only when the app's own health says ok (which on a real installation needs a check that ran and passed)
  const bar = await p.locator('header.topbar').first().innerText().catch(() => '');
  const real = projects.filter((x) => x.sample === false);
  if (real.length && real.every((x) => x.health !== 'ok') && /\bHealthy\b/.test(bar)) problems.push('the top bar says Healthy while the project health is ' + real.map((x) => x.health).join(','));
  notes.push('top bar: ' + bar.replace(/\s+/g, ' ').trim().slice(0, 80));
  const primary = await p.locator('nav[aria-label="Primary"] button, nav[aria-label="Settings"] button').allInnerTexts();
  const names = primary.map((t) => t.split('\n').map((x) => x.replace(/^[^A-Za-z]*/, '').trim()).find(Boolean)).filter(Boolean);
  notes.push('navigation: ' + names.join(', '));
  for (const n of names) {
    await navBtn(n).click(); await settle(600); await collect(n);
    for (const sub of await p.locator('.subnav button').allInnerTexts()) {
      await p.locator('.subnav button').filter({ hasText: new RegExp('^\\s*' + esc(sub.trim()) + '\\s*$') }).first().click(); await settle(500); await collect(n + ' > ' + sub.trim());
      for (const t of await p.locator('[role=tab]').allInnerTexts()) { await p.getByRole('tab', { name: t.trim(), exact: true }).first().click().catch(() => { }); await settle(300); await collect(n + ' > ' + sub.trim() + ' > ' + t.trim()); }
    }
    for (const t of await p.locator('[role=tab]').allInnerTexts()) { await p.getByRole('tab', { name: t.trim(), exact: true }).first().click().catch(() => { }); await settle(300); await collect(n + ' > ' + t.trim()); }
  }
  // the first row of a list, where there is one: a detail view is a screen too
  await navBtn('Work').click(); await settle(500);
  const row = p.locator('main .row, [role=main] .row').first();
  if (await row.count()) { await row.click().catch(() => { }); await settle(500); await collect('Work > first mission'); }
  // Dashboards (the top bar) and each one it lists
  await p.getByRole('button', { name: 'Dashboards', exact: true }).first().click().catch(() => { }); await settle(700); await collect('Dashboards');
  const titles = await p.evaluate(async () => { try { const r = await fetch('/api/dashboards'); return ((await r.json()).dashboards || []).map((d) => d.title); } catch { return []; } });
  notes.push('dashboards: ' + titles.join(', '));
  for (const t of titles) {                      // the picker only: Save view, Customize and the like change things and are never pressed
    await p.locator('main button').filter({ hasText: new RegExp('^\\s*' + esc(t) + '\\s*$') }).first().click({ timeout: 3000 }).catch(() => { }); await settle(500); await collect('Dashboards > ' + t);
  }
  // the project switcher
  await navBtn('Today').click(); await settle(400);
  await p.getByText('▾').first().click({ timeout: 2000 }).catch(() => { }); await settle(300); await collect('project switcher');
  await p.keyboard.press('Escape');
  // the Sidekick panel: the questions, in the panel
  const ask = p.getByLabel('Ask Sidekick').first();
  for (const q of cfg.questions) {
    await ask.fill(q, { timeout: 5000 }); await ask.press('Enter'); await p.waitForTimeout(1000); await settle(200);
    await collect('Sidekick: ' + q);
  }
  // About (a static page of the app)
  const about = await ctx.newPage(); await about.goto(cfg.base + '/about/'); await about.waitForTimeout(800); await collect('About', about); await about.close();
} catch (e) { problems.push('the sweep stopped: ' + String(e && e.stack || e).slice(0, 600)); }
// screenshots of the top-level screens, after the judging (a screenshot is slow on a loaded machine and must not slow or alter the sweep)
if (cfg.shots) {
  try {
    fs.mkdirSync(cfg.shots, { recursive: true });
    const shot = async (label) => { try { await p.screenshot({ path: path.join(cfg.shots, String(++shotN).padStart(2, '0') + '-' + label.replace(/[^A-Za-z0-9]+/g, '-').replace(/^-|-$/g, '') + '.png'), timeout: 30000 }); } catch { notes.push('no screenshot of ' + label); } };
    await p.goto(cfg.base + '/'); await settle(800);
    for (const n of ['Today', 'Approvals', 'Applications', 'Your context', 'Work', 'Activity', 'Automations', 'Connections', 'Settings']) { await navBtn(n).click().catch(() => { }); await settle(400); await shot(n); }
    await p.getByRole('button', { name: 'Dashboards', exact: true }).first().click().catch(() => { }); await settle(500); await shot('Dashboards');
    const ask = p.getByLabel('Ask Sidekick').first(); await ask.fill(cfg.questions[0], { timeout: 5000 }).catch(() => { }); await ask.press('Enter').catch(() => { }); await p.waitForTimeout(1000); await shot('Sidekick');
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
const result = { label: cfg.label, knownUiFindings: known, knownUiFindingsGone: cfg.expectSample ? [] : KNOWN.filter((k) => !seenKnown.has(k.screen + '\u0000' + k.hit)), expectSample: !!cfg.expectSample, screens: screens.length, notes, pageErrors, sentinelScreens: sentinelScreens.map((s) => ({ label: s.label, hits: s.sentinels.slice(0, 12) })),
  wordingScreens: wordingScreens.map((s) => ({ label: s.label, wording: s.wording })), sampleChipScreens: sampleChips.map((s) => s.label), problems, all: screens };
if (cfg.expectSample) {
  if (!sentinelScreens.length) result.problems.push('negative control: the hosted demo showed no sentinel in any screen');
} else {
  for (const s of sentinelScreens) result.problems.push(s.label + ': sentinel ' + s.sentinels.slice(0, 5).join(', '));
  for (const s of wordingScreens) result.problems.push(s.label + ': ' + s.wording.join(', '));
  for (const l of sampleChips.map((s) => s.label)) result.problems.push(l + ': a Sample chip on a real installation');
}
if (screens.length < 25) result.problems.push('only ' + screens.length + ' screens were reached');
fs.writeFileSync(cfg.out, JSON.stringify(result, null, 1));
console.log(JSON.stringify({ label: result.label, screens: result.screens, sentinelScreens: result.sentinelScreens.length, wordingScreens: result.wordingScreens.length, problems: result.problems }));
process.exit(result.problems.length ? 1 : 0);
