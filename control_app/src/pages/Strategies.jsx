import { Link } from 'react-router-dom';
import RangeSelect from '../components/RangeSelect.jsx';
import StrategyCard from '../components/StrategyCard.jsx';
import PlaceholderCard from '../components/PlaceholderCard.jsx';
import Empty from '../components/Empty.jsx';
import { IconChevron } from '../components/Icons.jsx';
import { iconForPath } from '../components/navIcons.jsx';
import Skeleton from '../components/Skeleton.jsx';
import { ErrorNotice } from '../components/Notices.jsx';
import { useStatus } from '../context/StatusContext.jsx';
import useRange from '../hooks/useRange.js';
import useStrategySummary from '../hooks/useStrategySummary.js';
import useCatalog from '../hooks/useCatalog.js';
import { upcomingEntries } from '../utils/catalog.js';
import { DASH, NA_TITLE, formatMoney } from '../utils/format.js';
import { rangeLabel } from '../utils/range.js';
import '../styles/overview.css';
import '../styles/catalog.css';

const isNum = (v) => typeof v === 'number' && Number.isFinite(v);
const SOURCE_LABEL = {
  status: 'run state',
  ledger: 'P&L',
  positions: 'open exposure',
  markets: 'series',
};

// "Coming up": catalog entries that do not trade yet. Nothing at all while loading or when the server has no catalog;
// a failed load (and nothing cached) is one line with Retry; the real cards above are never affected.
function ComingUp({ catalog, upcoming }) {
  const failed = catalog.error && !catalog.loaded;
  if (!failed && !catalog.loaded) return null;
  return (
    <section aria-labelledby="coming-up-title" data-testid="coming-up">
      <h2 className="hub-section-title" id="coming-up-title">
        Coming up
      </h2>
      {failed ? (
        <p className="hint error-text catalog-degraded" data-testid="catalog-degraded">
          Couldn't load the upcoming strategies.{' '}
          <button type="button" className="btn small" onClick={catalog.reload}>
            Retry
          </button>
        </p>
      ) : upcoming.length > 0 ? (
        <div className="placeholder-list">
          {upcoming.map((e) => (
            <PlaceholderCard key={e.id} entry={e} />
          ))}
        </div>
      ) : (
        <Empty what="No upcoming strategies yet" why="Ideas in the catalog show up here until they trade." compact />
      )}
    </section>
  );
}

/**
 * Strategies hub: one read-only card per strategy (run state, P&L for the range, open cost, last action),
 * composed client-side by useStrategySummary. Each source degrades on its own: a failed source shows a dash
 * in its figures and one "Couldn't load" line with Retry; the other figures still render. No switches here.
 * Below the cards: the "Coming up" section (catalog entries that do not trade yet, as placeholder cards) and a row
 * to the Research Pipeline. The catalog degrades on its own: if it fails, only that section says so.
 */
export default function Strategies() {
  const { status, unconfirmed } = useStatus();
  const [range, setRange] = useRange();
  const summary = useStrategySummary({ range, status });
  const { strategies, total, manual, errors } = summary;
  const failed = Object.keys(errors).filter((k) => errors[k] && SOURCE_LABEL[k]);
  const catalog = useCatalog();
  const stageById = Object.fromEntries(catalog.trading.map((t) => [t.id, t.stage]));
  const upcoming = upcomingEntries(catalog);
  const PipelineIcon = iconForPath('/strategies/pipeline');
  const first = summary.loading && strategies.every((s) => s.pnl == null) && failed.length === 0;

  return (
    <div className="page">
      <div className="page-head hub-head">
        <h1>Strategies</h1>
        <RangeSelect value={range} onChange={setRange} label="Range" />
      </div>
      {failed.length > 0 && (
        <p className="hint error-text" data-testid="hub-degraded">
          Couldn't load {failed.map((k) => SOURCE_LABEL[k]).join(', ')}.{' '}
          <button type="button" className="btn small" onClick={summary.reload}>
            Retry
          </button>
        </p>
      )}
      <ErrorNotice error={errors.strategies && !strategies.length ? errors.strategies : null} onRetry={summary.reload} />
      {first ? (
        <Skeleton rows={2} label="Loading strategies" />
      ) : (
        <div className="hub-cards" data-testid="strategy-cards">
          {strategies.map((s) => (
            <StrategyCard key={s.id} strategy={s} rangeText={rangeLabel(range).toLowerCase()} unconfirmed={unconfirmed} stage={stageById[s.id] || null} />
          ))}
        </div>
      )}
      <p className="home-scope" data-testid="hub-total">
        Total, maker and arbitrage:{' '}
        <span className="num" title={isNum(total.pnl) ? undefined : NA_TITLE}>
          {isNum(total.pnl) ? formatMoney(total.pnl, { sign: true }) : DASH}
        </span>
        {manual && (
          <>
            {' '}
            · You (manual, not in the total):{' '}
            <span className="num" title={isNum(manual.pnl) ? undefined : NA_TITLE}>
              {isNum(manual.pnl) ? formatMoney(manual.pnl, { sign: true }) : DASH}
            </span>
          </>
        )}
      </p>
      <ComingUp catalog={catalog} upcoming={upcoming} />
      <div className="menu pipeline-link">
        <Link to="/strategies/pipeline" className="menu-item" data-testid="pipeline-link">
          <span className="menu-icon" aria-hidden="true">
            {PipelineIcon && <PipelineIcon />}
          </span>
          <span className="menu-text">
            <span className="menu-label">Research Pipeline</span>
            <span className="menu-blurb">Where each idea stands, from idea to live</span>
          </span>
          <span className="menu-chevron" aria-hidden="true">
            <IconChevron />
          </span>
        </Link>
      </div>
    </div>
  );
}
