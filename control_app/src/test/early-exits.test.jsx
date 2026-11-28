import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import ReturnsCard from '../components/analytics/ReturnsCard.jsx';
import ExitBlocked from '../components/ExitBlocked.jsx';
import { sumCurves } from '../components/analytics/PnlCurve.jsx';
import { clearReturnsMemo } from '../hooks/useReturns.js';
import { setToken } from '../services/api.js';
import { analyticsSummary, analyticsTrades, mockMyTrades, mockReturns, MOCK_SOLD_TICKER } from '../services/mockAnalytics.js';
import { closesOf, openedCount, soldEarlyText, soldText, tradeChips, tradePnl } from '../utils/exits.js';
import { withSales } from '../utils/activity.js';
import { checkTrades } from './contractShape.js';
import { renderApp, stubApi, STATUS } from './helpers.jsx';

const NOW = Date.parse('2026-10-31T21:00:00Z');
const qs = (call) => new URL(call.path, 'http://x').searchParams;

const point = (date, pnl, cum_pnl, drawdown, maker_pnl = pnl, taker_pnl = 0) => ({ date, pnl, cum_pnl, drawdown, maker_pnl, taker_pnl });
// Bot: +4, -1, +2 = +5. You: nothing, -6.10, +1 = -5.10. Together: +4, -7.10, +3 = -0.10, deepest dip -7.10.
const BOT_CURVE = [point('2026-10-29', 4, 4, 0, 3, 1), point('2026-10-30', -1, 3, -1, -1, 0), point('2026-10-31', 2, 5, 0, 1, 1)];
const YOU_CURVE = [
  { date: '2026-10-30', pnl: -6.1, cum_pnl: -6.1, drawdown: -6.1 },
  { date: '2026-10-31', pnl: 1, cum_pnl: -5.1, drawdown: -5.1 },
];
const summaryWith = (curve, over = {}) => (call) => {
  const [, body] = analyticsSummary(qs(call), { mode: 'demo', nowMs: NOW });
  return { ...body, pnl_curve: curve, ...over };
};
const mineWith = (curve) => (call) => {
  const [, body] = mockMyTrades(qs(call), { nowMs: NOW });
  return { ...body, pnl_curve: curve };
};
function stub(extra = {}) {
  return stubApi({
    'GET /api/status': STATUS,
    'GET /api/analytics/summary': summaryWith(BOT_CURVE),
    'GET /api/analytics/trades': (c) => analyticsTrades(qs(c), { mode: 'demo', nowMs: NOW }),
    'GET /api/analytics/my-trades': mineWith(YOU_CURVE),
    ...extra,
  });
}
const tabs = () => within(screen.getByRole('group', { name: 'Whose P&L to draw' }));
const chartLabel = () => within(screen.getByRole('group', { name: 'Whose P&L to draw' }).closest('section, .card')).getByRole('img').getAttribute('aria-label');

beforeEach(() => {
  setToken('tok');
  clearReturnsMemo();
});
afterEach(() => vi.unstubAllGlobals());

describe('sumCurves', () => {
  it('adds by date and recomputes the running total and drawdown of the summed line', () => {
    expect(sumCurves([BOT_CURVE, YOU_CURVE])).toEqual([
      { date: '2026-10-29', pnl: 4, cum_pnl: 4, drawdown: 0 },
      { date: '2026-10-30', pnl: -7.1, cum_pnl: -3.1, drawdown: -7.1 },
      { date: '2026-10-31', pnl: 3, cum_pnl: -0.1, drawdown: -4.1 },
    ]);
  });

  it('widens the date axis without adding money, and reads the daily step from cum_pnl when pnl is missing', () => {
    const out = sumCurves([[{ date: '2026-10-30', cum_pnl: 2 }, { date: '2026-10-31', cum_pnl: 1.5 }]], ['2026-10-29']);
    expect(out.map((p) => p.pnl)).toEqual([0, 2, -0.5]);
    expect(out.at(-1)).toMatchObject({ cum_pnl: 1.5, drawdown: -0.5 });
  });
});

describe('P&L chart tabs', () => {
  it('Cumulative | Maker | Taker | You, each with its own total, drawdown and scope line', async () => {
    const user = userEvent.setup();
    stub();
    renderApp('/analytics');
    await screen.findByTestId('totals');
    await waitFor(() => expect(screen.queryByTestId('you-not-loaded')).toBeNull());
    expect(tabs().getAllByRole('button').map((b) => b.textContent)).toEqual(['Cumulative', 'Maker', 'Taker', 'You']);
    expect(tabs().getByRole('button', { name: 'Cumulative' })).toHaveAttribute('aria-pressed', 'true');
    expect(chartLabel()).toMatch(/^Bot and your trades\. .*: -\$0\.10\. Largest drawdown -\$7\.10/);
    expect(screen.getByTestId('scope-chartCumulative')).toHaveTextContent('bot and your trades');

    await user.click(tabs().getByRole('button', { name: 'Maker' }));
    expect(chartLabel()).toMatch(/^Bot maker fills\. .*\+\$3\.00\. Largest drawdown -\$1\.00/);
    await user.click(tabs().getByRole('button', { name: 'Taker' }));
    expect(chartLabel()).toMatch(/^Bot taker fills\. .*\+\$2\.00/);
    await user.click(tabs().getByRole('button', { name: 'You' }));
    expect(chartLabel()).toMatch(/^Your trades\. .*from Oct 29 to Oct 31: -\$5\.10\. Largest drawdown -\$6\.10/);
    expect(screen.getByTestId('scope-chartYou')).toHaveTextContent('your own trades only');
  });

  it('asks my-trades for the same time zone as the summary', async () => {
    const calls = stub();
    renderApp('/analytics');
    await waitFor(() => expect(calls.some((c) => c.key === 'GET /api/analytics/my-trades')).toBe(true));
    const zone = qs(calls.find((c) => c.key === 'GET /api/analytics/summary')).get('tz');
    expect(qs(calls.find((c) => c.key === 'GET /api/analytics/my-trades')).get('tz')).toBe(zone);
  });

  it('my trades failing: Cumulative says so and is labelled bot only; Maker and Taker still draw; You offers a retry', async () => {
    const user = userEvent.setup();
    stub({ 'GET /api/analytics/my-trades': [500, { detail: 'boom' }] });
    renderApp('/analytics');
    await waitFor(() => expect(screen.getByTestId('you-not-loaded')).toHaveTextContent('Your trades not loaded. This line is the bot only.'));
    expect(chartLabel()).toMatch(/^Bot only\. .*\+\$5\.00/);
    await user.click(tabs().getByRole('button', { name: 'Maker' }));
    expect(screen.queryByTestId('you-not-loaded')).toBeNull();
    expect(chartLabel()).toMatch(/^Bot maker fills/);
    await user.click(tabs().getByRole('button', { name: 'You' }));
    const note = screen.getByTestId('you-not-loaded');
    expect(note).toHaveTextContent('Your trades not loaded.');
    expect(within(note.parentElement).getByRole('button', { name: /retry|try again/i })).toBeInTheDocument();
    expect(within(note.parentElement).queryByTestId('pnl-curve')).toBeNull();
  });

  it('my trades still loading: the bot line is announced as bot only', async () => {
    stub({ 'GET /api/analytics/my-trades': () => new Promise(() => {}) });
    renderApp('/analytics');
    expect(await screen.findByTestId('you-not-loaded')).toHaveTextContent('Your trades not loaded yet. This line is the bot only.');
  });

  it('no trades of yours: says the line is the bot alone, and You shows an empty line', async () => {
    const user = userEvent.setup();
    stub({ 'GET /api/analytics/my-trades': mineWith([]) });
    renderApp('/analytics');
    expect(await screen.findByTestId('you-none')).toHaveTextContent('bot alone');
    await user.click(tabs().getByRole('button', { name: 'You' }));
    expect(screen.getByTestId('you-empty')).toBeInTheDocument();
  });

  it('only your trades settled: the chart still shows', async () => {
    stub({
      'GET /api/analytics/summary': summaryWith([], {
        totals: { settled_fills: 0, contracts: 0, cost: 0, pnl: 0, roi: null, win_rate: null, open_fills: 0, max_drawdown: 0 },
      }),
    });
    renderApp('/analytics');
    await waitFor(() => expect(screen.getByRole('group', { name: 'Whose P&L to draw' })).toBeInTheDocument());
    expect(chartLabel()).toMatch(/-\$5\.10/);
    expect(screen.getByText('No settled trades yet.')).toBeInTheDocument();
  });
});

const period = (start, over = {}) => ({
  start_local: start, end_local: start, start_utc: `${start}T00:00:00Z`, end_utc: `${start}T23:59:59Z`, label: start.slice(5), partial: false,
  elapsed_hours: null, realized_pnl: 0, by_strategy: { maker: 0, arb: 0 }, settled_fills: 0, fills_by_strategy: { maker: 0, arb: 0 }, base: 500,
  return_rate: 0, return_reason: 'ok', flows_in_period: { count: 0, net: 0, deposits: 0, withdrawals: 0 }, equity_change: 0,
  you: { settled_fills: 0, realized_pnl: 0 }, small_sample: false, empty: true, ...over,
});
const returnsBody = (periods, over = {}) => ({
  env: 'demo', days: 30, granularity: 'day', tz_used: 'UTC', generated_utc: '2026-10-31T21:00:00Z', attribution: 'x', label: 'demo, indicative only',
  small_sample_threshold: 5, min_base: 10, truncated: false, periods,
  totals: { realized_pnl: periods.reduce((a, p) => a + p.realized_pnl, 0), settled_fills: periods.reduce((a, p) => a + p.settled_fills, 0) },
  notes: ['Your own trades are not included (2 settled, -6.10)', 'Whole periods only; percentages are not additive'], ...over,
});
function mountReturns(periods) {
  stubApi({ 'GET /api/analytics/returns': () => returnsBody(periods) });
  return render(
    <MemoryRouter>
      <ReturnsCard days={30} env={undefined} onUseDays={() => {}} />
    </MemoryRouter>,
  );
}

describe('Returns bars with your trades', () => {
  const mixed = () => [
    period('2026-10-30', { realized_pnl: 2, by_strategy: { maker: 2, arb: 0 }, settled_fills: 6, return_rate: 0.004, empty: false }),
    period('2026-10-31', { you: { settled_fills: 2, realized_pnl: -6.1 } }),
  ];

  it('a You segment, legend entry, readout and table column; the percent says bot only', async () => {
    const user = userEvent.setup();
    mountReturns(mixed());
    const bars = await screen.findAllByTestId('returns-bar');
    expect(document.querySelectorAll('.rt-you')).toHaveLength(1);
    const key = screen.getByRole('list', { name: 'Chart key' });
    expect(key).toHaveTextContent('You');
    expect(key).toHaveTextContent('Bot total');
    expect(screen.getByTestId('returns-you')).toHaveTextContent('You −$6.10 (2 settled)');
    expect(screen.getByTestId('returns-readout')).toHaveTextContent('bot only');
    expect(screen.getByTestId('returns-readout')).toHaveTextContent('No bot settlements');
    expect(bars[1]).toHaveAccessibleName(/bot, .*bot only, no bot settlements, you −\$6\.10/);
    expect(screen.getByTestId('returns-you-note')).toHaveTextContent('not in the bot total or the percentages');
    // the server's older note about your trades is not repeated under the card
    expect(screen.queryByText(/Your own trades are not included/)).toBeNull();
    expect(screen.getByText('Whole periods only; percentages are not additive')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Show as table' }));
    const table = screen.getByRole('table');
    expect(within(table).getAllByRole('columnheader').map((h) => h.textContent.trim())).toEqual(
      ['Period', 'Maker', 'Arbitrage', 'Bot Total', 'You', 'Fills', 'Bot Return', 'Details'],
    );
    expect(within(table).getAllByRole('row')[1]).toHaveTextContent('−$6.10');
  });

  it('a window with only your trades still shows', async () => {
    mountReturns([period('2026-10-31', { you: { settled_fills: 1, realized_pnl: 1.5 } })]);
    expect(await screen.findAllByTestId('returns-bar')).toHaveLength(1);
    expect(screen.queryByTestId('empty')).toBeNull();
    expect(screen.getByTestId('returns-you')).toHaveTextContent('+$1.50');
    expect(document.querySelector('[data-empty="false"] .rt-you')).not.toBeNull();
  });

  it('a server without `you` shows no You segment, legend or column', async () => {
    const bare = mixed().map(({ you, ...p }) => p); // eslint-disable-line no-unused-vars
    mountReturns(bare);
    await screen.findAllByTestId('returns-bar');
    expect(screen.queryByTestId('returns-you')).toBeNull();
    expect(screen.getByRole('list', { name: 'Chart key' })).not.toHaveTextContent('You');
  });

  it('the mock server sends your money by period', () => {
    const [, body] = mockReturns({ granularity: 'day', days: 30 }, { nowMs: NOW });
    expect(body.periods.some((p) => p.you.realized_pnl !== 0)).toBe(true);
  });
});

const CLOSE = {
  fill_id: 'c1', ts: '2026-10-28T12:00:00Z', ticker: 'KXTEST-26NOV26-A', series: 'KXTEST', side: 'yes', kind: 'taker', price: 0.7, count: 10,
  fee: 0.1, cost: 0, status: 'closed', result: null, pnl: null, source: 'you', closes: { count: 10, side: 'no', price: 0.3, source: 'bot' }, exit: null,
};
const SOLD = {
  ...CLOSE, fill_id: 's1', ts: '2026-10-27T12:00:00Z', side: 'no', kind: 'maker', price: 0.9, fee: 0, cost: 9, pnl: -6.1, source: 'bot',
  settled_utc: '2026-10-28T12:00:00Z', closes: null, exit: { count: 10, price: 0.3, ts: '2026-10-28T12:00:00Z', pnl: -6.1 },
};

describe('trade rows', () => {
  it('words a sale and a sold row, never Won or Lost for a closed row', () => {
    expect(soldText(CLOSE.closes)).toBe('SOLD NO @ 30¢ × 10');
    expect(tradeChips(CLOSE).map((c) => c.text)).toEqual(['Sale']);
    expect(tradeChips(SOLD).map((c) => c.text)).toEqual(['Sold early @ 30¢']);
    expect(tradeChips({ ...SOLD, status: 'closed', exit: null }).map((c) => c.text)).toEqual(['Closed']);
    const part = { ...SOLD, status: 'settled', result: 'win', exit: { ...SOLD.exit, count: 4 } };
    expect(tradeChips(part).map((c) => c.text)).toEqual(['Won', 'Sold 4 early @ 30¢']);
    expect(soldEarlyText(part)).toBe('Sold 4 early @ 30¢');
    expect(tradePnl(CLOSE)).toBeNull();
    expect(tradePnl(SOLD)).toBe(-6.1);
    expect(tradePnl({ ...SOLD, status: 'open', pnl: null, exit: { ...SOLD.exit, count: 4 } })).toBeNull();
    expect(openedCount({ ...CLOSE, count: 14 })).toBe(4);
  });

  it('ignores `action` and older rows: no `closes` means no sale', () => {
    expect(closesOf({ action: 'sell', side: 'no', count: 3 })).toBeNull();
    expect(tradeChips({ status: 'open' }).map((c) => c.text)).toEqual(['Open']);
    expect(tradeChips({ status: 'settled', result: 'loss' }).map((c) => c.text)).toEqual(['Lost']);
  });

  it('Trade History shows the sale and the sold row', async () => {
    stub({ 'GET /api/analytics/trades': { total: 2, offset: 0, limit: 50, trades: [CLOSE, SOLD] } });
    renderApp('/analytics?tab=trades');
    const list = await screen.findByRole('list', { name: 'Trades' });
    const [sale, sold] = within(list).getAllByTestId('trade-row');
    expect(within(sale).getByTestId('sale-lines')).toHaveTextContent('SOLD NO @ 30¢ × 10');
    expect(sale).toHaveTextContent("Closed the bot's contracts. The result is booked on the sold trade.");
    expect(sale).not.toHaveTextContent(/Won|Lost|YES @/);
    expect(within(sold).getByText('Sold early @ 30¢')).toBeInTheDocument();
    expect(within(sold).getByTestId('exit-line')).toHaveTextContent(/Sold 10 of 10 @ 30¢ on .*−\$6\.10 after fees/);
    expect(sold).not.toHaveTextContent(/Won|Lost/);
  });

  it('Trade History offers the Closed status only when the server sends the fields', async () => {
    const { exit, closes, ...old } = SOLD; // eslint-disable-line no-unused-vars
    stub({ 'GET /api/analytics/trades': { total: 1, offset: 0, limit: 50, trades: [{ ...old, status: 'open', pnl: null }] } });
    renderApp('/analytics?tab=trades');
    await screen.findByTestId('trade-row');
    const status = screen.getByRole('combobox', { name: 'Status', hidden: true });
    expect([...status.options].map((o) => o.value)).toEqual(['', 'settled', 'open']);
  });

  it('My Trades shows the sale, the part-sold row and keeps them out of Won or Lost', async () => {
    stub();
    renderApp('/analytics?tab=trades');
    const my = await screen.findByTestId('my-trades');
    const rows = await within(my).findAllByTestId('my-trade-row');
    const sales = rows.filter((r) => within(r).queryByTestId('sale-lines'));
    expect(sales.length).toBeGreaterThan(0);
    for (const r of sales) expect(r).not.toHaveTextContent(/Won|Lost/);
    expect(my).toHaveTextContent('SOLD NO @ 30¢ × 10');
  });

  it('the mock trade rows match the contract, sales included', () => {
    const [, body] = analyticsTrades(new URLSearchParams('days=30&limit=200'), { mode: 'demo', nowMs: NOW });
    expect(checkTrades(body, { limit: 200, offset: 0 })).toEqual([]);
    expect(body.trades.some((t) => t.status === 'closed' && t.exit)).toBe(true);
    const [, closed] = analyticsTrades(new URLSearchParams('days=30&status=closed&source=all'), { mode: 'demo', nowMs: NOW });
    expect(closed.trades.some((t) => t.closes)).toBe(true);
  });

  it('the contract checker refuses a closed row with a result or a malformed sale', () => {
    const base = { ...SOLD, series: 'KXTEST', band: 'other', ttc_hours: null, ttc_band: null, cell: null, fill_quality: null, strategy: 'maker' };
    const check = (t) => checkTrades({ total: 1, offset: 0, limit: 50, trades: [t] });
    expect(check(base)).toEqual([]);
    expect(check({ ...base, result: 'win' })).not.toEqual([]);
    expect(check({ ...base, closes: { count: 1, side: 'maybe', price: 0.3, source: 'bot' } })).not.toEqual([]);
  });
});

describe('Activity sales', () => {
  const fills = [
    { fill_id: 'f1', ts: '2026-10-28T12:00:00Z', ticker: 'KXTEST-26NOV26-A', side: 'yes', action: 'sell', price: 0.7, count: 10, source: 'you', strategy: null, closes: { count: 10, side: 'no', price: 0.3, source: 'bot' } },
    { fill_id: 'f2', ts: '2026-10-28T11:00:00Z', ticker: 'KXTEST-26NOV26-B', side: 'no', action: 'sell', price: 0.9, count: 2, source: 'bot', strategy: 'maker' },
  ];
  const items = [{ utc: '2026-10-28T13:00:00Z', event: 'quote', ticker: 'KXTEST-26NOV26-C', source: 'bot', strategy: 'maker' }];

  it('adds only the fills that sold something, newest first; an older response is unchanged', () => {
    const at = (r) => r.utc || r.ts;
    expect(withSales({ items, fills }, at).map((r) => r.ticker)).toEqual(['KXTEST-26NOV26-C', 'KXTEST-26NOV26-A']);
    expect(withSales({ items }, at)).toBe(items);
    expect(withSales({ items, fills: [fills[1]] }, at)).toBe(items);
  });

  it('shows "SOLD NO @ 30¢ × 10" under the You source filter', async () => {
    const user = userEvent.setup();
    stubApi({ 'GET /api/status': STATUS, 'GET /api/activity': { items, fills }, 'GET /api/strategies': [200, []] });
    renderApp('/activity');
    const line = await screen.findByTestId('sale-lines');
    expect(line).toHaveTextContent('SOLD NO @ 30¢ × 10');
    expect(line).toHaveTextContent("Closed the bot's contracts.");
    expect(line).not.toHaveTextContent('booked');
    await user.click(within(screen.getByRole('group', { name: 'Filter by source' })).getByRole('button', { name: 'You' }));
    expect(screen.getByTestId('sale-lines')).toBeInTheDocument();
    expect(screen.queryByText('KXTEST-26NOV26-C')).toBeNull();
  });
});

describe('Not rebuying line', () => {
  it('says how many markets, with the tickers inside', () => {
    render(<ExitBlocked tickers={['KXTEST-26NOV26-A', 'KXTEST-26NOV26-B']} />);
    const box = screen.getByTestId('exit-blocked');
    expect(box.querySelector('summary')).toHaveTextContent('Not rebuying 2 markets you sold');
    expect(within(box).getAllByRole('listitem').map((li) => li.textContent)).toEqual(['KXTEST-26NOV26-A', 'KXTEST-26NOV26-B']);
    expect(box).toHaveTextContent('can still fill before that pass');
  });

  it.each([[[]], [null], [undefined]])('renders nothing for %j', (tickers) => {
    const { container } = render(<ExitBlocked tickers={tickers} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('appears on Home from /api/status, and not with an older server', async () => {
    stubApi({ 'GET /api/status': { ...STATUS, exit_blocked: [MOCK_SOLD_TICKER] } });
    const first = renderApp('/');
    expect(await screen.findByTestId('exit-blocked')).toHaveTextContent('Not rebuying 1 market you sold');
    first.unmount();
    vi.unstubAllGlobals();
    stubApi({ 'GET /api/status': STATUS });
    renderApp('/');
    await screen.findByTestId('home-total');
    expect(screen.queryByTestId('exit-blocked')).toBeNull();
  });
});
