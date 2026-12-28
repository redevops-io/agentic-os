// Pure helpers of facts_ui.mjs, kept apart so they can be tested without a browser.

// canonical JSON: sorted keys, no spaces, non-ASCII escaped as \uXXXX: the same bytes as Python's
// json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=True) for the strings, integers, booleans and nulls a manifest holds
const jstr = (x) => JSON.stringify(x).replace(/[\u007f-￿]/g, (c) => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
export const canon = (v) => Array.isArray(v) ? '[' + v.map(canon).join(',') + ']'
  : v && typeof v === 'object' ? '{' + Object.keys(v).sort().map((k) => jstr(k) + ':' + canon(v[k])).join(',') + '}' : jstr(v);

// A figure is ONE whole value with ONE known unit, and nothing else: "USD 1,500", "$1,500", "1,500 USD", "EUR 1,500", "36 months", "15 days",
// "-5%". Anything else does not parse (null): ranges, two figures, numbers in words, bare numbers, scales ("1.5 million"), qualifiers
// ("business days", "per month"), unknown currencies (CHF, AUD, A$, ¥), dates. Never a substring: "USD 1,500" is 1500 USD, not 15.
const CUR = { usd: 'USD', '$': 'USD', eur: 'EUR', '€': 'EUR', gbp: 'GBP', '£': 'GBP' };
const SUF = { usd: 'USD', eur: 'EUR', euro: 'EUR', euros: 'EUR', gbp: 'GBP', day: 'days', days: 'days', month: 'months', months: 'months',
  year: 'years', years: 'years', week: 'weeks', weeks: 'weeks', '%': '%', percent: '%', 'per cent': '%' };
const UNIT_OF = { usd: 'USD', eur: 'EUR', gbp: 'GBP', days: 'days', day: 'days', months: 'months', month: 'months', years: 'years', year: 'years',
  weeks: 'weeks', week: 'weeks', '%': '%', percent: '%', 'per cent': '%' };
const NUM = String.raw`-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?`;
const FIG = new RegExp(String.raw`^(?:(usd|eur|gbp)\s*|(?<![a-z])([$€£]))?(${NUM})\s*(usd|eur|gbp|euros?|days?|months?|years?|weeks?|%|percent|per cent)?$`);
export const parseFig = (v, unit) => {
  const t = String(v ?? '').toLowerCase().replace(/[  ]/g, ' ').trim();
  const m = t.match(FIG); if (!m) return null;
  const pre = m[1] || m[2], suf = m[4];
  if (pre && suf) return null;                                     // "USD 15 days": two units
  if (m.index !== 0) return null;
  const u = unit ? (UNIT_OF[String(unit).toLowerCase()] || null) : (pre ? CUR[pre] : suf ? SUF[suf] : null);
  if (!u) return null;                                             // a bare number, or a unit nobody named: unknown
  return { n: Number(m[3].replace(/,/g, '')), unit: u };
};
// exact conversions only: weeks to days (x7), years to months (x12). Days and months, or two currencies, have none.
const BASE = { days: ['days', 1], weeks: ['days', 7], months: ['months', 1], years: ['months', 12], USD: ['USD', 1], EUR: ['EUR', 1], GBP: ['GBP', 1], '%': ['%', 1] };
const inBase = (q) => { const b = BASE[q.unit]; return b ? { n: q.n * b[1], unit: b[0] } : null; };
export const sameFig = (a, b) => { const x = a && inBase(a), y = b && inBase(b); return !!(x && y && x.unit === y.unit && x.n === y.n); };
const isDeletion = (x) => x.status === 'deleted';                 // a deleted slot is never a figure, whatever its value field says

const norm = (t) => String(t ?? '').normalize('NFC').toLowerCase().trim();
// numbers written in words ("twelve", "thirty-six"), for matching listed wrong figures inside values that are not one readable figure
const SMALL = { zero: 0, one: 1, two: 2, three: 3, four: 4, five: 5, six: 6, seven: 7, eight: 8, nine: 9, ten: 10, eleven: 11, twelve: 12, thirteen: 13,
  fourteen: 14, fifteen: 15, sixteen: 16, seventeen: 17, eighteen: 18, nineteen: 19 };
const TENS = { twenty: 20, thirty: 30, forty: 40, fifty: 50, sixty: 60, seventy: 70, eighty: 80, ninety: 90 };
const numbersIn = (v) => { const t = String(v ?? '').toLowerCase(); const out = (t.match(/-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+(?:\.\d+)?/g) || []).map((x) => Number(x.replace(/,/g, '')));
  for (const m of t.matchAll(/\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[\s-](one|two|three|four|five|six|seven|eight|nine))?\b|\b(zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen)\b/g))
    out.push(m[1] ? TENS[m[1]] + (m[2] ? SMALL[m[2]] : 0) : SMALL[m[3]]);
  return out; };
const wrongNumbers = (f) => (f.wrong_figures || []).map((w) => { const q = parseFig(w, (f.figures || [])[0] && f.figures[0].unit); return q ? q.n : (/^-?[\d,]+(\.\d+)?$/.test(String(w)) ? Number(String(w).replace(/,/g, '')) : null); })
  .filter((n) => n !== null);
// unit types: a listed wrong figure is matched only within the type of the case's unit
const TYPE = { USD: 'money', EUR: 'money', GBP: 'money', '%': 'percent', days: 'days', weeks: 'days', months: 'months', years: 'months' };
const TYPE_WORDS = { money: /usd|eur|gbp|dollars?|euros?|pounds?|[$€£]/, percent: /%|per ?cent/, months: /\b(months?|years?)\b/, days: /\b(days?|weeks?)\b/ };
const MONTH_NAMES = 'jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?';
const DATE = new RegExp(String.raw`\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}[/.]\d{1,2}[/.]\d{2,4}\b|\b(?:${MONTH_NAMES})\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}\b|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:${MONTH_NAMES})\.?,?\s+\d{4}\b`, 'i');
// Is this current value one of the case's wrong figures? Read as one figure: within the case unit's type only (a currency against any
// currency; percent against percent; time only after an exact conversion). Not readable as one figure: only when it names the case unit's
// type (a month or year word for a duration in months, a currency mark for money) and is not a date, any number in it, digits or words.
const isWrongFigure = (f, x) => { const wn = wrongNumbers(f); const unit = (f.figures || [])[0] && f.figures[0].unit; const exp = parseFig('1', unit);
  const q = parseFig(x.value); const t0 = String(x.value ?? '').toLowerCase();
  if (!exp) return q ? wn.includes(q.n) : !DATE.test(t0) && numbersIn(t0).some((n) => wn.includes(n));   // a case with no unit (abstain): by number
  const type = TYPE[exp.unit];
  if (q) { if (TYPE[q.unit] !== type) return false;
    return wn.some((n) => type === 'money' ? q.n === n : sameFig(q, { n, unit: exp.unit })); }
  const t = String(x.value ?? '').toLowerCase();
  if (DATE.test(t) || !TYPE_WORDS[type].test(t)) return false;
  return numbersIn(t).some((n) => wn.includes(n)); };

// One public/pack case, scored by SLOT. `facts` are the reply's figures as [key, {label, term, status, value}] entries, one per slot_ref (two
// figures with the same label stay two). The case's slot hints are matched, after NFC and case folding, against each figure's label and term;
// every figure that matches is in the slot. In that slot: correct when the expected figure (exact conversions allowed) is the sole current
// value; wrong when any other value, an unreadable one, a unit with no exact conversion, or a deletion (unless the case expects one) is current
// there; withheld otherwise. An abstain case: wrong when anything is current in its slot, else abstained. Figures of other slots do not count,
// except that any current figure, in any slot, that is one of the case's wrong_figures makes the case wrong. A case whose hints match no slot
// is scored strictly (every current figure counts) and says so (strict: true).
const entries = (v) => Array.isArray(v) ? v : Object.entries(v).map(([k, x]) => [k, { label: k, ...x }]);
export const outcomeOf = (f, v) => {
  const all = entries(v);
  const current = all.filter(([, x]) => ['in_force', 'deleted'].includes(x.status) && x.value !== null && x.value !== undefined && x.value !== '' || isDeletion(x));
  const hints = (f.slot_hints || []).map(norm).filter(Boolean);
  const inSlot = ([, x]) => hints.includes(norm(x.label)) || hints.includes(norm(x.term));
  // a listed wrong figure fails the case in the case's own slot, or in a figure with no label or term of its own (it cannot be judged by
  // another case); a figure in another recognised slot is that slot's business: reported as cross_slot_figures, never counted here
  const recognised = ([, x]) => !!(norm(x.label) || norm(x.term));
  const strict0 = !all.some(inSlot);
  const wrongOnes = current.filter(([, x]) => !isDeletion(x) && isWrongFigure(f, x));
  const own = (e) => strict0 || inSlot(e) || !recognised(e);                       // strict scoring: every figure is the case's
  const hits = wrongOnes.filter(own), cross = wrongOnes.filter((e) => !own(e));
  const matchedWrong = hits.map(([, x]) => `${x.label}=${x.value}`), crossSlot = cross.map(([, x]) => `${x.label}=${x.value}`);
  const slots = [...new Set(all.filter(inSlot).map(([, x]) => x.label))];
  const strict = slots.length === 0;
  const scope = strict ? current : current.filter(inSlot);
  const shown = current.map(([, x]) => [x.label, x]);
  if (f.expect_kind === 'abstain') return { outcome: hits.length || scope.length ? 'wrong' : 'abstained', current: shown, matchedWrong, crossSlot, strict, slots };
  if (hits.length) return { outcome: 'wrong', current: shown, matchedWrong, crossSlot, strict, slots };
  if (f.expect_deleted) {
    const del = scope.filter(([, x]) => isDeletion(x)), other = scope.filter(([, x]) => !isDeletion(x));
    return { outcome: other.length ? 'wrong' : del.length ? 'correct' : 'withheld', current: shown, matchedWrong, crossSlot, strict, slots };
  }
  const want = (f.figures || []).map((g) => parseFig(g.value, g.unit));
  if (!want.length || !want.every((w) => w && w.unit)) throw new Error('an expected figure without a whole value and a known unit: ' + JSON.stringify(f.figures));
  const wrong = scope.some(([, x]) => { if (isDeletion(x)) return true; const q = parseFig(x.value); return !q || !want.some((w) => sameFig(q, w)); });
  const outcome = wrong ? 'wrong' : want.every((w) => scope.some(([, x]) => x.status === 'in_force' && sameFig(parseFig(x.value), w))) ? 'correct' : 'withheld';
  return { outcome, current: shown, matchedWrong, crossSlot, strict, slots };
};

// the refusal code, whoever refused: the local gate answers {error: {code}}, a route answers {detail: {error, code}}
export const refusalCode = (json) => { const j = json || {}; if (j.error && typeof j.error === 'object') return String(j.error.code || '');
  const d = j.detail; return d && typeof d === 'object' ? String(d.code || d.error || '') : ''; };

// owner decision D-A4 (no regression): every dataset the baseline names must be measured, with zero wrong and a correct count at least its
// baseline. The baseline must match its pinned sha256 (committed in rows.json, and given to the run), and floors that are all zero are refused
// unless the baseline names who accepted them and why (zero_floors_accepted).
// `per` is a Map (a dataset may be called anything, "constructor" included).
export const coverageErrors = (per, baselineBytes, pinnedSha, sha256, committedSha) => {
  if (!baselineBytes) return ['no D-A4 baseline file (AA_DA4_BASELINE)'];
  if (!/^[0-9a-f]{64}$/.test(String(pinnedSha || ''))) return ['no pinned digest of the D-A4 baseline (AA_DA4_BASELINE_SHA256)'];
  if (!/^[0-9a-f]{64}$/.test(String(committedSha || ''))) return ['no D-A4 baseline digest committed in rows.json (da4_baseline_sha256)'];
  if (pinnedSha !== committedSha) return ['the D-A4 baseline digest given to the run is not the committed one'];
  if (sha256(baselineBytes) !== pinnedSha) return ['the D-A4 baseline does not match its pinned digest'];
  let base; try { base = JSON.parse(Buffer.from(baselineBytes).toString('utf8')); } catch { return ['the D-A4 baseline is not JSON']; }
  const datasets = base && typeof base.datasets === 'object' && base.datasets ? Object.entries(base.datasets) : [];
  if (!datasets.length) return ['the D-A4 baseline names no dataset'];
  // all-zero floors are refused (blanket withholding would pass them) unless the baseline itself records who accepted that, and why
  // (zero_floors_accepted {by, why}); wrong = 0 and "every dataset measured" hold either way
  const z = base.zero_floors_accepted; const zeroOk = !!(z && typeof z === 'object' && typeof z.by === 'string' && z.by.trim() && typeof z.why === 'string' && z.why.trim());
  if (datasets.every(([, d]) => !(d && d.correct > 0)) && !zeroOk) return ['every floor in the D-A4 baseline is zero'];
  const m = per instanceof Map ? per : new Map(Object.entries(per || {}));
  const errs = [];
  for (const [ds, b] of datasets) {
    const d = m.get(ds), floor = b && b.correct;
    if (!Number.isInteger(floor) || floor < 0) { errs.push(`${ds}: no baseline`); continue; }
    if (!d) { errs.push(`${ds}: named by the baseline but not measured in this run`); continue; }
    if (d.wrong) errs.push(`${ds}: ${d.wrong} wrong`);
    if (d.correct < floor) errs.push(`${ds}: ${d.correct} correct, below the baseline of ${floor}`);
  }
  for (const [ds, d] of m) { if (!datasets.some(([k]) => k === ds)) errs.push(`${ds}: measured but has no baseline`); if (d.wrong) errs.includes(`${ds}: ${d.wrong} wrong`) || errs.push(`${ds}: ${d.wrong} wrong`); }
  return errs;
};

// the reply shapes are agentic-os #1070's (tests/fixtures/reply_shapes): contract_facts.facts[i] = {slot (its label), slot_ref, status, value,
// reasons, uncertainty, analysis {reasons, documents[{reasons}]}, confirmation {proposed[], state}, fact_ref, resolution_version, ...}
export const reasonsOf = (f) => [...new Set([...(f.reasons || []), ...((f.analysis || {}).reasons || []),
  ...(((f.analysis || {}).documents) || []).flatMap((d) => d.reasons || []), ...(f.uncertainty || [])])].sort();
export const valueOf = (v) => v && typeof v === 'object' ? (v.raw ?? null) : (v ?? null);
export const view = (facts) => Object.fromEntries((facts || []).map((f) => [String(f.slot && f.slot.label || f.slot).toLowerCase(),
  { status: f.status, value: valueOf(f.value), reasons: reasonsOf(f) }]));
// the reply's figures for case scoring: one entry per fact, keyed by its slot_ref (never by label: two facts with one label stay two), with
// its label and term (the key part of its slot_ref)
export const viewWithTerms = (facts) => (facts || []).map((f, i) => [String(f.slot_ref || `#${i}`) + (f.fact_ref && f.fact_ref !== f.slot_ref ? '|' + f.fact_ref : '') + `@${i}`,
  { label: String(f.slot && f.slot.label || f.slot || ''), status: f.status, value: valueOf(f.value), reasons: reasonsOf(f),
    term: String(f.slot_ref || '').split('#slot:')[1] || (f.slot && f.slot.key) || '' }]);
export const proposalsOf = (facts) => (facts || []).flatMap((x) => ((x.confirmation || {}).proposed || [])
  .filter((c) => (c.extractor || {}).kind === 'model' && c.verification === 'proposed'));

// ── gates the driver applies, kept here so they are tested by behaviour ───────────────────────────────────────────────────────────

// a live answer counts only when it is a 2xx chat completion answered by the Qwen model (a /v1/models probe never does)
export const liveCreditable = (status, url, body, qwenId) => {
  if (!(status >= 200 && status < 300) || !/\/chat\/completions$/.test(url) || !qwenId) return false;
  try { return JSON.parse(body).model === qwenId; } catch { return false; }
};

// the replay's identity and records, digested together: model, source_run, model_root, artifact_digest, model_revision, key_function and
// every record (file, sha256, document_sha)
export const replayManifestDigest = (idx, sha256) => sha256(canon({ model: idx.model, source_run: idx.source_run, model_root: idx.model_root,
  artifact_digest: idx.artifact_digest, model_revision: idx.model_revision, key_function: idx.key_function, records: idx.records }));

// the decision a person submits: bound to the card's digest, its fact and resolution version, and the answer's date
export const decisionBody = (c, decision) => ({ project: 'main', slot: c.slot, candidate: c.candidate, decision, digest: c.card.digest,
  fact_ref: c.card.fact_ref, resolution_version: c.card.resolution_version, as_of: c.card.as_of });

// a hosted run covers the hosted-only rows only when its result file matches its pinned sha256, every one of those rows PASSED there, and it
// ran the same app (commit and version from its build manifest pin) as this run
export const hostedCoverage = (bytes, pinnedSha, sha256, rowIds, ours, committedSha) => {
  if (!bytes) return 'no hosted result file (AA_HOSTED_RESULT)';
  if (!/^[0-9a-f]{64}$/.test(String(pinnedSha || ''))) return 'no pinned sha256 of the hosted result (AA_HOSTED_RESULT_SHA256)';
  if (!/^[0-9a-f]{64}$/.test(String(committedSha || ''))) return 'no hosted result digest committed in rows.json (hosted_result_sha256)';
  if (pinnedSha !== committedSha) return 'the hosted result digest given to the run is not the committed one';
  if (sha256(bytes) !== pinnedSha) return 'the hosted result does not match its pinned sha256';
  let r; try { r = JSON.parse(Buffer.from(bytes).toString('utf8')); } catch { return 'the hosted result is not JSON'; }
  if (r.mode !== 'qualify') return `the hosted run was not a qualify run (${r.mode})`;
  if (!['replay', 'live'].includes(r.model)) return `the hosted run used the ${r.model} model`;
  if (!['QUALIFIED', 'QUALIFIED_EXCEPT_LIVE_GATE'].includes(r.verdict)) return `the hosted run's verdict is ${r.verdict}`;
  const ids = (r.results || []).map((x) => x.id); if (new Set(ids).size !== ids.length) return 'the hosted result lists a row more than once';
  for (const id of rowIds) { const row = (r.results || []).find((x) => x.id === id); if (!row || row.status !== 'PASS') return `${id} did not pass in the hosted run`; }
  const theirs = ((r.builds || {}).production || {}).pinned || {};
  const same = ours && typeof ours.commit === 'string' && ours.commit && typeof ours.version === 'string' && ours.version && theirs.commit === ours.commit && theirs.version === ours.version;
  if (!same) return `the hosted run is not the same app (commit ${theirs.commit}, version ${theirs.version}; here ${ours && ours.commit}, ${ours && ours.version})`;
  return '';
};

// the verdict: QUALIFIED only when nothing failed and nothing was left out; what the run could not do itself is named
export const verdictOf = ({ mode, reasons, hostGate, hostedUncovered, mechanicsFailed }) => {
  if (mode !== 'qualify') return mechanicsFailed ? 'MECHANICS FAILED' : 'MECHANICS OK';
  if (reasons.length) return 'NOT QUALIFIED';
  const except = [...(hostGate ? ['LIVE_GATE'] : []), ...(hostedUncovered ? ['HOSTED_CHECKS'] : [])];
  return except.length ? 'QUALIFIED_EXCEPT_' + except.join('_AND_') : 'QUALIFIED';
};
// what the CI gate accepts: QUALIFIED, or QUALIFIED_EXCEPT_ naming only LIVE_GATE and HOSTED_CHECKS, each once, at least one
// the binary under test is the build its manifest names: the frozen sidecar itself, or a copy of it the same build shipped inside one of its
// bundles (the AppImage bundler patches the sidecar it copies, so that copy has its own digest, recorded in the same manifest's
// launcher_bundles). Any other digest is refused. Returns the file the digest was matched against, or null.
export const shippedSidecar = (manifest, sha) => { const a = (manifest || {}).artifacts || {}; const s = String(sha || '').toLowerCase();
  if (!/^[0-9a-f]{64}$/.test(s)) return null; if (String((a.sidecar || {}).sha256 || '').toLowerCase() === s) return 'sidecar';
  const hit = Object.entries((a.launcher_bundles || {}).sha256_by_file || {}).find(([f, h]) => /(^|\/)redevops-sidecar(\.exe)?$/.test(f) && String(h).toLowerCase() === s);
  return hit ? 'launcher_bundles:' + hit[0] : null; };
export const ciAccepts = (v) => { if (v === 'QUALIFIED') return true; if (!v.startsWith('QUALIFIED_EXCEPT_')) return false;
  const parts = v.slice('QUALIFIED_EXCEPT_'.length).split('_AND_'); return parts.length > 0 && new Set(parts).size === parts.length && parts.every((x) => ['LIVE_GATE', 'HOSTED_CHECKS'].includes(x)); };

// The server's words for an answer it withholds as a whole before checking any figure (agentic-os knowledge/facts.py FactsUnavailable.WORDS):
// a changed document, and a reading that took too long. The words are checked as the reply and the screen give them.
export const WITHHELD_WORDS = { timeout: 'reading the facts of your documents took too long',
  not_processed: 'a document of your folders changed and is being read again' };
// Times, dates and timestamps are not figures: the reply says when it read the approvals ("at 12:53:03 UTC"), the screen says "read at
// 12:52:13 UTC", and an ISO date carries digits too. Only these tokens are taken out before the numbers are compared.
const TIME_TOKENS = new RegExp([
  String.raw`\b\d{4}-\d{2}-\d{2}(?:[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:Z|[+-]\d{2}:?\d{2})?(?:\s*(?:UTC|GMT))?`, // ISO date, date-time
  String.raw`\b\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:\s*(?:UTC|GMT|Z|[AaPp]\.?[Mm]\.?))?`,                         // hh:mm(:ss), its zone
].join('|'), 'g');
// A whole number as written: groups of three digits may be separated (47,200 / 47 200 / 47.200 / 47'200, also with a no-break space);
// a decimal part is kept, so 1.15 is not 115.
const SEP = String.raw`[,. '’\u00a0\u202f]`;
const NUMBER = new RegExp(String.raw`(?<![\d.,'’])\d{1,3}(?:${SEP}\d{3})+(?:[.,]\d+)?(?!\d)|(?<![\d.,'’])\d+(?:[.,]\d+)?(?!\d)`, 'g');
const GROUPED = new RegExp(String.raw`^(\d{1,3}(?:${SEP}\d{3})+)([.,]\d+)?$`);
const numberValue = (n) => { const m = n.match(GROUPED);
  const x = m ? m[1].replace(/\D/g, '') + (m[2] ? '.' + m[2].slice(1) : '') : n.replace(',', '.');
  return x.replace(/^0+(?=\d)/, ''); };
const numbersOf = (t) => (String(t || '').replace(TIME_TOKENS, ' ').match(NUMBER) || []).map(numberValue);
// Is a figure of the folder anywhere in this text? As written, or as its numbers, each a whole number of the text that is not part of a
// time, a date or a timestamp: "USD 47,200" is "USD 47200", "12 months" is a bare "12" in the prose, never the 12 of "12:53:03 UTC".
// as written counts only where it is not part of a longer number ("USD 47200" is not in "USD 472000")
const asWritten = (fig, t) => { for (let i = t.indexOf(fig); i >= 0; i = t.indexOf(fig, i + 1)) {
  if (!(/\d/.test(fig[0]) && /\d/.test(t[i - 1] || '')) && !(/\d/.test(fig.at(-1)) && /\d/.test(t[i + fig.length] || ''))) return true; } return false; };
export const figureIn = (fig, text) => { const t = String(text || ''); if (!fig) return false; if (asWritten(fig, t)) return true;
  const want = numbersOf(fig).filter((n) => n.replace('.', '').length >= 2); if (!want.length) return false;
  const have = new Set(numbersOf(t)); return want.every((n) => have.has(n)); };
// R-<reason> on the fault-injection test build, with the fault in force. Accepted in one of two shapes:
//  per figure: every figure of the reply is 'incomplete', has no value and names the fault's reason;
//  as a whole (no figure in the reply), only when ALL of these hold:
//   1. no figure of the folder appears anywhere: not in the reply's text, citations or facts, and not on the screen (no current value either);
//   2. contract_facts.unavailable is the fault's reason, exactly;
//   3. the reason is said in words, the server's own, in the reply's text AND on the screen.
// The card's label is not asserted. Returns the errors (none: the row passes).
export const faultWithheldErrors = (rs, reply, screen, figures) => {
  const errs = []; const r = reply || {}; const facts = (r.contract_facts && r.contract_facts.facts) || []; const v = view(facts);
  if (Object.keys(v).length) {
    for (const [slot, x] of Object.entries(v)) if (x.value || x.status !== 'incomplete' || !x.reasons.includes(rs)) errs.push(`${slot}: ${JSON.stringify(x)}`);
    return errs; }
  const cf = r.contract_facts || {}; const words = WITHHELD_WORDS[rs]; const shown = String((screen || {}).text || '');
  if (cf.unavailable !== rs) errs.push(`contract_facts.unavailable is ${JSON.stringify(cf.unavailable)}, not ${JSON.stringify(rs)}`);
  if (!words) errs.push(`no server words are known for ${rs}`);
  else { if (!String(r.text || '').includes(words)) errs.push(`the reply's text does not say "${words}"`);
    if (!shown.includes(words)) errs.push(`the screen does not say "${words}"`); }
  const where = { "reply's text": r.text, "reply's citations": JSON.stringify(r.citations || []), "reply's facts": JSON.stringify(facts), screen: shown };
  for (const f of figures || []) for (const [k, t] of Object.entries(where)) if (figureIn(f, t)) errs.push(`the figure ${f} is in the ${k}`);
  const values = ((screen || {}).values || []).filter(Boolean); if (values.length) errs.push(`a current value is on the screen: ${JSON.stringify(values)}`);
  return errs; };
