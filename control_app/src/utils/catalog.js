// Strategy catalog words: the stage and tier of an idea, in plain language, plus small helpers that shape
// GET /api/catalog for the Strategies hub, the Research Pipeline page and the strategy overview.
// Read-only data: nothing here changes trading. Stage ids are the API's enum (pipeline order).

export const STAGE_ORDER = ['idea', 'registered', 'testing', 'candidate', 'confirmed', 'live_small', 'live', 'parked', 'retired'];

export const STAGE_LABEL = {
  idea: 'Idea',
  registered: 'Registered',
  testing: 'Testing',
  candidate: 'Candidate',
  confirmed: 'Confirmed',
  live_small: 'Live, small',
  live: 'Live',
  parked: 'Parked',
  retired: 'Retired',
};

// Plain-language meaning of each stage (the legend on the Research Pipeline page and the chip tooltip).
export const STAGE_HELP = {
  idea: 'Written down. Nothing is measured yet.',
  registered: 'The test plan is written down before any result is looked at.',
  testing: 'The test is running or being analysed.',
  candidate: 'Passed the first test. Waiting to be confirmed on new data.',
  confirmed: 'Held up on data it had not seen. Not trading yet.',
  live_small: 'Trading with a small stake while we watch it.',
  live: 'Trading as a full strategy.',
  parked: 'On hold. It may come back later.',
  retired: 'Stopped for good. Kept for the record.',
};

// Tone is a meaning, never the only carrier: the label is always shown. Quiet by default, green only when trading.
export const STAGE_TONE = {
  idea: 'muted',
  registered: 'muted',
  testing: 'muted',
  candidate: 'accent',
  confirmed: 'accent',
  live_small: 'ok',
  live: 'ok',
  parked: 'muted',
  retired: 'muted',
};

export const TIER_HELP = {
  0: 'Nothing measured yet.',
  1: 'A measured inefficiency: the data shows something, but not yet a way to profit from it.',
  2: 'A tradable edge: it should still pay after costs.',
};

export const TIER_NAME = { 0: 'No tier', 1: 'Tier 1', 2: 'Tier 2' };

export const stageLabel = (stage) => STAGE_LABEL[stage] || String(stage || '').replace(/_/g, ' ') || 'Unknown';
export const stageTone = (stage) => STAGE_TONE[stage] || 'muted';
export const tierName = (tier) => TIER_NAME[tier] || `Tier ${tier}`;

// Stages that are "coming up": not trading as a full strategy yet and not shelved. A `live` entry already has (or is
// described by) a real strategy page; `parked` and `retired` are history, shown on the pipeline page only.
const UPCOMING = new Set(['idea', 'registered', 'testing', 'candidate', 'confirmed', 'live_small']);

const isObj = (v) => v && typeof v === 'object' && !Array.isArray(v);

/** Defensive shape of the API body: always { entries, trading, stages }, arrays of plain objects. */
export function normalizeCatalog(data) {
  const d = isObj(data) ? data : {};
  const list = (v) => (Array.isArray(v) ? v.filter((x) => isObj(x) && x.id) : []);
  const stages = Array.isArray(d.stages) && d.stages.length ? d.stages.filter((s) => typeof s === 'string') : STAGE_ORDER;
  return { entries: list(d.entries), trading: list(d.trading), stages, updated: d.updated || null };
}

/** Catalog entries for the "Coming up" section: upcoming stages only, minus ids that are real strategies. */
export function upcomingEntries(catalog) {
  const real = new Set((catalog.trading || []).map((t) => t.id));
  return (catalog.entries || []).filter((e) => UPCOMING.has(e.stage) && !real.has(e.id));
}

/**
 * Rows for the Research Pipeline page: every catalog entry plus the strategies that trade (maker, arbitrage),
 * unless the catalog already has an entry with the same id. Each row: { id, name, stage, tier, headline, explainer,
 * to? } where `to` is the strategy page of a trading row.
 */
export function pipelineRows(catalog, strategyPath, shortName) {
  const have = new Set((catalog.entries || []).map((e) => e.id));
  const trading = (catalog.trading || [])
    .filter((t) => !have.has(t.id))
    .map((t) => ({
      id: t.id,
      name: shortName(t.name, t.id),
      stage: t.stage,
      tier: t.tier,
      headline: t.headline || '',
      explainer: t.explainer || '',
      to: strategyPath(t.id),
    }));
  return [...(catalog.entries || []), ...trading];
}

/** Group rows by stage in the given order (stages with no rows are left out). Unknown stages go last. */
export function groupByStage(rows, stages = STAGE_ORDER) {
  const known = new Set(stages);
  const order = [...stages, ...[...new Set(rows.map((r) => r.stage))].filter((s) => !known.has(s))];
  return order
    .map((stage) => ({ stage, rows: rows.filter((r) => r.stage === stage) }))
    .filter((g) => g.rows.length > 0);
}
