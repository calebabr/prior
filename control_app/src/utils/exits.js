// Positions the owner sold early (docs/ANALYTICS_CONTRACT.md: `exit`, `closes`, status "closed").
// Pure functions. Every field is optional: an older server sends none of them and nothing changes.
// `closes` marks the fill that did the selling; `exit` marks the row whose contracts were sold.
// The fill's raw `action` is never used to decide direction.
import { cents, isNum } from './analytics.js';
import { num } from './format.js';

const SIDES = ['yes', 'no'];
const WHOSE = { bot: "the bot's contracts", you: 'your contracts', mixed: "the bot's contracts and yours" };

/** The sale made by this fill, {side, price, count, source}, or null. `side` is the side that was sold. */
export function closesOf(row) {
  const c = row && row.closes;
  if (!c || !SIDES.includes(c.side) || !isNum(c.count) || c.count <= 0) return null;
  return c;
}

/** The early sale of this row's contracts, {count, price, ts, pnl}, or null. */
export function exitOf(row) {
  const e = row && row.exit;
  if (!e || !isNum(e.count) || e.count <= 0) return null;
  return e;
}

/** Contracts of a closing fill that opened a new position instead of closing one. */
export function openedCount(row) {
  const c = closesOf(row);
  if (!c) return 0;
  const n = Number(row.count) - c.count;
  return Number.isFinite(n) && n > 0.005 ? Math.round(n * 100) / 100 : 0;
}

const qty = (n) => num(n, Number.isInteger(n) ? 0 : 2);

/** "SOLD NO @ 36¢ × 10" */
export function soldText(closes) {
  return `SOLD ${closes.side.toUpperCase()} @ ${cents(closes.price)} × ${qty(closes.count)}`;
}

export function whoseText(source) {
  return WHOSE[source] || 'contracts held';
}

/** "Sold early @ 36¢", or "Sold 4 early @ 36¢" when only part of the row was sold. */
export function soldEarlyText(row) {
  const e = exitOf(row);
  if (!e) return '';
  const part = isNum(row.count) && e.count < row.count - 0.005;
  return `${part ? `Sold ${qty(e.count)} early` : 'Sold early'} @ ${cents(e.price)}`;
}

/**
 * The status chips of a trade row, in order: [{key, tone, text}]. A "closed" row never reads Won or Lost: it is the
 * sale itself ("Sale"), or its contracts were sold ("Sold early"). A partly sold row keeps its held status too.
 */
export function tradeChips(row) {
  const out = [];
  const sold = exitOf(row) ? { key: 'sold', tone: 'accent', text: soldEarlyText(row) } : null;
  if (row.status === 'closed') {
    if (sold) return [sold];
    return [closesOf(row) ? { key: 'sale', tone: 'accent', text: 'Sale' } : { key: 'closed', tone: 'muted', text: 'Closed' }];
  }
  if (row.status !== 'settled') out.push({ key: 'open', tone: 'muted', text: 'Open' });
  else if (row.result === 'win') out.push({ key: 'won', tone: 'ok', text: 'Won' });
  else if (row.result === 'loss') out.push({ key: 'lost', tone: 'danger', text: 'Lost' });
  else out.push({ key: 'settled', tone: 'muted', text: 'Settled' });
  if (sold) out.push(sold);
  return out;
}

/** The money figure to show for a row, or null (an open row, or a sale whose result sits on the sold trade). */
export function tradePnl(row) {
  const booked = row.status === 'settled' || row.status === 'closed' || !!exitOf(row);
  return booked && isNum(row.pnl) ? row.pnl : null;
}
