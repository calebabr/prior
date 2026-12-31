import { ArbOverview } from './ArbitrageViews.jsx';
import { MakerOverview } from '../Markets.jsx';
import useCatalog from '../../hooks/useCatalog.js';
import '../../styles/catalog.css';

// Overview of one strategy: Arbitrage (state, Stop line, scanner, top opportunities) or Maker (state, passes, exposure).
// A short plain-words paragraph about what the strategy does comes first (from the catalog, GET /api/catalog); if the
// catalog cannot be read, the paragraph is simply left out.
export default function StrategyOverview({ id }) {
  const { trading } = useCatalog();
  const about = trading.find((t) => t.id === id);
  return (
    <div data-testid="strategy-overview" data-strategy={id}>
      {about && about.explainer && (
        <section className="strat-explainer" data-testid="strategy-explainer" aria-label="About this strategy">
          <p>{about.explainer}</p>
        </section>
      )}
      {id === 'arb' ? <ArbOverview /> : <MakerOverview />}
    </div>
  );
}
