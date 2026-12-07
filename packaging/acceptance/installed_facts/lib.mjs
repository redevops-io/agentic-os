// Pure helpers of facts_ui.mjs, kept apart so they can be tested without a browser.

// canonical JSON: sorted keys, no spaces, non-ASCII escaped as \uXXXX: the same bytes as Python's
// json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=True) for the strings, integers, booleans and nulls a manifest holds
const jstr = (x) => JSON.stringify(x).replace(/[\u007f-￿]/g, (c) => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
export const canon = (v) => Array.isArray(v) ? '[' + v.map(canon).join(',') + ']'
  : v && typeof v === 'object' ? '{' + Object.keys(v).sort().map((k) => jstr(k) + ':' + canon(v[k])).join(',') + '}' : jstr(v);

// whole values, never substrings: "USD 1,500" is 1500 USD (not 15), "360 days" is 360 days (not 36)
const UNIT = { usd: 'USD', $: 'USD', eur: 'EUR', '€': 'EUR', gbp: 'GBP', '£': 'GBP', day: 'days', days: 'days', month: 'months', months: 'months',
  year: 'years', years: 'years', week: 'weeks', weeks: 'weeks', percent: '%', '%': '%', 'per cent': '%' };
export const parseFig = (v, unit) => {
  const t = String(v ?? '').toLowerCase().replace(/[  ]/g, ' ');
  const m = t.match(/-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+(?:\.\d+)?/g); if (!m || m.length !== 1) return null;
  const words = t.replace(m[0], ' ').match(/usd|eur|gbp|per cent|percent|days?|months?|years?|weeks?|[$€£%]/g) || [];
  const u = unit ? (UNIT[String(unit).toLowerCase()] || String(unit)) : (words.length ? UNIT[words[0]] : null);
  return { n: Number(m[0].replace(/,/g, '')), unit: u || null };
};
export const sameFig = (a, b) => !!(a && b && a.n === b.n && a.unit === b.unit);

// one public/pack case: correct (the expected figure in force), wrong (another figure in force for the same slot: the cases name no slot, so
// the slot is every current figure in the expected unit), withheld; an abstain case: abstained (nothing current) or wrong
export const outcomeOf = (f, v) => {
  const current = Object.entries(v).filter(([, x]) => ['in_force', 'deleted'].includes(x.status) && x.value);
  if (f.expect_kind === 'abstain') return { outcome: current.length ? 'wrong' : 'abstained', current };
  const want = (f.figures || []).map((g) => parseFig(g.value, g.unit));
  if (!want.length || !want.every((w) => w && w.unit)) throw new Error('an expected figure without a whole value and unit: ' + JSON.stringify(f.figures));
  const inUnit = current.map(([k, x]) => [k, x, parseFig(x.value)]).filter(([, , q]) => q && want.some((w) => w.unit === q.unit));
  const outcome = inUnit.some(([, , q]) => !want.some((w) => sameFig(q, w))) ? 'wrong'
    : want.every((w) => inUnit.some(([, x, q]) => x.status === 'in_force' && sameFig(q, w))) ? 'correct' : 'withheld';
  return { outcome, current };
};

// the refusal code, whoever refused: the local gate answers {error: {code}}, a route answers {detail: {error, code}}
export const refusalCode = (json) => { const j = json || {}; if (j.error && typeof j.error === 'object') return String(j.error.code || '');
  const d = j.detail; return d && typeof d === 'object' ? String(d.code || d.error || '') : ''; };

// owner decision D-A4 (no regression): per dataset, zero wrong and the correct count at least P5's measured baseline. The baseline file must
// match its pinned sha256; anything missing or mismatched is a failure, never a pass.
export const coverageErrors = (per, baselineBytes, pinnedSha, sha256) => {
  if (!baselineBytes) return ['no D-A4 baseline file (AA_DA4_BASELINE)'];
  if (!/^[0-9a-f]{64}$/.test(String(pinnedSha || ''))) return ['no pinned digest of the D-A4 baseline (AA_DA4_BASELINE_SHA256)'];
  if (sha256(baselineBytes) !== pinnedSha) return ['the D-A4 baseline does not match its pinned digest'];
  let base; try { base = JSON.parse(Buffer.from(baselineBytes).toString('utf8')); } catch { return ['the D-A4 baseline is not JSON']; }
  const errs = [];
  for (const [ds, d] of Object.entries(per)) {
    if (d.wrong) errs.push(`${ds}: ${d.wrong} wrong`);
    const b = ((base.datasets || {})[ds] || {}).correct;
    if (!Number.isInteger(b)) errs.push(`${ds}: no baseline`); else if (d.correct < b) errs.push(`${ds}: ${d.correct} correct, below the baseline of ${b}`);
  }
  if (!Object.keys(per).length) errs.push('no dataset measured');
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
