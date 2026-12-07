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
export const sameFig = (a, b) => !!(a && b && a.n === b.n && a.unit === b.unit);

// one public/pack case: correct (the expected figure in force), wrong, or withheld; an abstain case: abstained (nothing current) or wrong.
// Wrong: any current value (in force or deleted) that is not exactly one known-unit figure, or a figure in the expected unit with another
// value (the cases name no slot, so the slot is every current figure in the expected unit). An unreadable current value is never "withheld".
export const outcomeOf = (f, v) => {
  const current = Object.entries(v).filter(([, x]) => ['in_force', 'deleted'].includes(x.status) && x.value !== null && x.value !== undefined && x.value !== '');
  if (f.expect_kind === 'abstain') return { outcome: current.length ? 'wrong' : 'abstained', current };
  const want = (f.figures || []).map((g) => parseFig(g.value, g.unit));
  if (!want.length || !want.every((w) => w && w.unit)) throw new Error('an expected figure without a whole value and a known unit: ' + JSON.stringify(f.figures));
  const parsed = current.map(([k, x]) => [k, x, parseFig(x.value)]);
  if (parsed.some(([, , q]) => !q)) return { outcome: 'wrong', current };
  const inUnit = parsed.filter(([, , q]) => want.some((w) => w.unit === q.unit));
  const outcome = inUnit.some(([, , q]) => !want.some((w) => sameFig(q, w))) ? 'wrong'
    : want.every((w) => inUnit.some(([, x, q]) => x.status === 'in_force' && sameFig(q, w))) ? 'correct' : 'withheld';
  return { outcome, current };
};

// the refusal code, whoever refused: the local gate answers {error: {code}}, a route answers {detail: {error, code}}
export const refusalCode = (json) => { const j = json || {}; if (j.error && typeof j.error === 'object') return String(j.error.code || '');
  const d = j.detail; return d && typeof d === 'object' ? String(d.code || d.error || '') : ''; };

// owner decision D-A4 (no regression): every dataset the baseline names must be measured, with zero wrong and a correct count at least its
// baseline. The baseline must match its pinned sha256 (committed in rows.json, and given to the run), and floors that are all zero are refused.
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
  if (datasets.every(([, d]) => !(d && d.correct > 0))) return ['every floor in the D-A4 baseline is zero'];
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
export const proposalsOf = (facts) => (facts || []).flatMap((x) => ((x.confirmation || {}).proposed || [])
  .filter((c) => (c.extractor || {}).kind === 'model' && c.verification === 'proposed'));
