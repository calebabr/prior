import { formatMoney, formatTime, num } from '../utils/format.js';
import { cents, signCls } from '../utils/analytics.js';
import { closesOf, exitOf, openedCount, soldText, whoseText } from '../utils/exits.js';
import '../styles/exits.css';

/**
 * The lines of a fill that sold contracts: "SOLD NO @ 36¢ × 10", whose contracts they were, and any part of the same
 * fill that opened a new position. Renders nothing for an ordinary fill.
 */
export function SaleLines({ row, booked = true }) {
  const c = closesOf(row);
  if (!c) return null;
  const opened = openedCount(row);
  return (
    <div className="sale" data-testid="sale-lines">
      <p className="sale-line num">{soldText(c)}</p>
      <p className="sale-sub muted">
        Closed {whoseText(c.source)}.{booked && ' The result is booked on the sold trade.'}
      </p>
      {opened > 0 && (
        <p className="sale-sub muted">
          The rest of this fill bought {String(row.side || '').toUpperCase()} @ {cents(row.price)} × {num(opened, Number.isInteger(opened) ? 0 : 2)}.
        </p>
      )}
    </div>
  );
}

/** Under a row whose contracts were sold: how many, the sale price, when, and the sale's result with fees. */
export function ExitLine({ row }) {
  const e = exitOf(row);
  if (!e) return null;
  return (
    <p className="sale-sub muted" data-testid="exit-line">
      Sold {num(e.count, Number.isInteger(e.count) ? 0 : 2)} of {num(row.count, Number.isInteger(row.count) ? 0 : 2)} @ {cents(e.price)}
      {e.ts ? ` on ${formatTime(e.ts, { withDate: true })}` : ''}
      {Number.isFinite(e.pnl) && (
        <>
          : <span className={`num ${signCls(e.pnl)}`}>{formatMoney(e.pnl, { sign: true })}</span> after fees
        </>
      )}
    </p>
  );
}
