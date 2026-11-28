import { useMemo, useState } from 'react';
import Card from '../Card.jsx';
import HelpIcon from '../HelpIcon.jsx';
import PnlScope from '../PnlScope.jsx';
import { ErrorNotice, Loading } from '../Notices.jsx';
import PnlCurve, { sumCurves } from './PnlCurve.jsx';

export const CHART_TABS = [
  { key: 'cumulative', label: 'Cumulative', scope: 'chartCumulative' },
  { key: 'maker', label: 'Maker', scope: 'chartMaker' },
  { key: 'taker', label: 'Taker', scope: 'chartTaker' },
  { key: 'you', label: 'You', scope: 'chartYou' },
];

/** Your daily curve for the selected window, or null while it is not loaded. An empty list means no settled trades. */
export function youCurveOf(my) {
  const data = my && my.current;
  return data ? (Array.isArray(data.pnl_curve) ? data.pnl_curve : []) : null;
}

/** Why your trades are not on screen, with a retry after a failure. */
function NotLoaded({ my, children }) {
  return (
    <>
      <p className="notice notice-warn" role="status" data-testid="you-not-loaded">
        {children}
      </p>
      {my.failed && <ErrorNotice error={my.error} onRetry={my.reload} />}
    </>
  );
}

/**
 * The P&L line chart (summary tab): Cumulative (bot plus you, added by day) | Maker | Taker (bot only) | You
 * (my-trades). Drawdown belongs to the line shown. Without your trades, Cumulative says so and labels the line
 * "bot only"; Maker and Taker never depend on them.
 */
export default function PnlChartCard({ botCurve, hasSplit, my, tz }) {
  const [tab, setTab] = useState('cumulative');
  const kind = (tab === 'maker' || tab === 'taker') && !hasSplit ? 'cumulative' : tab;
  const you = youCurveOf(my);
  const botDates = useMemo(() => botCurve.map((p) => p.date), [botCurve]);
  const both = useMemo(() => (you ? sumCurves([botCurve, you]) : null), [botCurve, you]);
  const mine = useMemo(() => (you && you.length ? sumCurves([you], botDates) : []), [you, botDates]);
  const current = CHART_TABS.find((t) => t.key === kind);

  let body;
  if (kind === 'maker' || kind === 'taker') {
    body = <PnlCurve key={kind} points={botCurve} kind={kind} who={`Bot ${kind} fills`} />;
  } else if (kind === 'you') {
    if (!you) {
      body = my.failed ? <NotLoaded my={my}>Your trades not loaded.</NotLoaded> : <Loading text="Loading your trades…" />;
    } else if (!mine.length) {
      body = (
        <p className="muted small" data-testid="you-empty">
          No settled or sold trades of yours in this window.
        </p>
      );
    } else {
      body = <PnlCurve key="you" points={mine} who="Your trades" />;
    }
  } else if (both) {
    body = (
      <>
        {!you.length && (
          <p className="hint" data-testid="you-none">
            You have no settled or sold trades in this window, so this line is the bot alone.
          </p>
        )}
        <PnlCurve key="both" points={both} who="Bot and your trades" />
      </>
    );
  } else {
    body = (
      <>
        <NotLoaded my={my}>{my.failed ? 'Your trades not loaded.' : 'Your trades not loaded yet.'} This line is the bot only.</NotLoaded>
        <PnlCurve key="bot" points={botCurve} who="Bot only" />
      </>
    );
  }

  return (
    <Card
      title={
        <>
          Cumulative P&amp;L
          <HelpIcon term="pnl" />
        </>
      }
    >
      <div className="segmented seg-4 compact pnl-tabs" role="group" aria-label="Whose P&L to draw">
        {CHART_TABS.map((t) => (
          <button
            key={t.key}
            type="button"
            className={kind === t.key ? 'active' : ''}
            aria-pressed={kind === t.key}
            disabled={(t.key === 'maker' || t.key === 'taker') && !hasSplit}
            onClick={() => setTab(t.key)}
          >
            {t.label}
          </button>
        ))}
      </div>
      {body}
      <PnlScope id={current.scope} ctx={{ tz }} />
      <p className="hint">
        Cumulative = bot + you. Maker = the bot's resting bids that got filled; taker = its arbitrage legs
        <HelpIcon term="maker-taker" />.
      </p>
    </Card>
  );
}
