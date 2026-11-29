// One registry of what every P&L figure measures and which date rule it uses. A new strategy or figure is one entry
// here; <PnlScope id="..."/> renders it. Entries are a string or a function of a small context ({ tz }).
// Keep each to one short line: they sit under the number.

export const TODAY_EMPTY = 'No settlements yet today';
export const TODAY_UNAVAILABLE = 'Unavailable';
export const TODAY_BOT_EMPTY = 'No bot settlements yet today';

/**
 * Today's figure for "Maker and arbitrage": the bot's own (pnl_today.bot). An older server without that field gives
 * the total, flagged `withYou` so the label says it includes your trades. `onlyYours`: only your trades settled.
 */
export function todayFigure(status) {
  const t = (status && status.pnl_today) || {};
  const isNum = (v) => typeof v === 'number' && Number.isFinite(v);
  if ('bot' in t) return { value: t.bot, withYou: false, onlyYours: !isNum(t.bot) && isNum(t.total) };
  return { value: t.total, withYou: true, onlyYours: false };
}

/**
 * Today's P&L display kind from /api/status: 'value' | 'none' | 'unavailable'.
 * pnl_today_state: 'settled' -> value, 'none_yet' -> none (never $0.00), anything else ('unavailable') -> unavailable.
 * An older server without the field falls back to whether a number is present.
 */
export function todayKind(status) {
  if (!status) return 'value';
  const st = status.pnl_today_state;
  if (st === 'settled') return 'value';
  if (st === 'none_yet') return 'none';
  if (typeof st === 'string' && st) return 'unavailable';
  const t = status.pnl_today && status.pnl_today.total;
  return typeof t === 'number' && Number.isFinite(t) ? 'value' : 'none';
}

/** "America/Chicago" -> "America/Chicago"; "UTC" or nothing -> "UTC". Display only; the server validates the zone. */
export function zoneLabel(tz) {
  return typeof tz === 'string' && tz && tz !== 'UTC' ? tz.replace(/_/g, ' ') : 'UTC';
}

export const PNL_SCOPES = {
  // Overview
  maker: 'Realized, maker fills only, by settlement date (UTC)',
  makerByFill: 'Realized, maker fills only, by fill date (UTC)',
  arbRealized: 'Realized, arbitrage fills only, by settlement date (UTC)',
  makerArb: 'Realized, maker + arbitrage, by settlement date (UTC)',
  today: ({ tz } = {}) => `Realized, settled since midnight ${zoneLabel(tz)} (bot and manual)`,
  todayShort: ({ tz } = {}) => `Settled since midnight ${zoneLabel(tz)}`,
  bySource: ({ tz } = {}) => `Realized by source, settled since midnight ${zoneLabel(tz)}`,
  bySourcePeriod: 'Realized by source, by fill date (UTC) within the chosen period',
  // Analytics
  analytics: ({ tz } = {}) => `Realized, maker + arbitrage, by settlement date (${zoneLabel(tz)})`,
  // The P&L line chart, one per tab. A position sold early counts on the day it was sold.
  chartCumulative: ({ tz } = {}) => `Realized, bot and your trades, by settlement or sale date (${zoneLabel(tz)})`,
  chartMaker: ({ tz } = {}) => `Realized, bot maker fills only, by settlement or sale date (${zoneLabel(tz)})`,
  chartTaker: ({ tz } = {}) => `Realized, bot arbitrage fills only, by settlement or sale date (${zoneLabel(tz)})`,
  chartYou: ({ tz } = {}) => `Realized, your own trades only, by settlement or sale date (${zoneLabel(tz)})`,
  // Analytics returns (per day, week or month)
  returns: 'Realized P&L by settlement date, your time zone, over starting balance adjusted for deposits and withdrawals',
  // Account
  period: 'Realized, bot fills in this period, by fill date (UTC)',
  equity: 'Equity minus deposits, open positions at cost',
  // Arbitrage
  arbGuaranteed: 'Guaranteed at execution, not yet realized',
  // Shadow
  shadow: 'Simulated estimate. No orders were placed, so this is not real P&L',
};

/** The text for a scope id, or '' for an unknown id. */
export function scopeText(id, ctx) {
  const e = PNL_SCOPES[id];
  return typeof e === 'function' ? e(ctx || {}) : e || '';
}
