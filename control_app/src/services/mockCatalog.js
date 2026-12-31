// Mock GET /api/catalog: the three stand-in entries (same as control_api/db/catalog_example.json) plus the two
// strategies that trade, with the public wording of control_api/services/catalog.py. Stand-ins only: no real names.
// Scenarios (setMockScenario): catalog-down (HTTP 500), catalog-missing (HTTP 404, an older server), catalog-empty
// (no entries).

const ENTRIES = [
  {
    id: 'example-edge-a', name: 'Example edge A', stage: 'live', tier: 2,
    headline: 'Stand-in entry: a strategy that is running.',
    explainer: 'A stand-in example for the public repo. It shows how a running strategy reads in the catalog: what it bets on, why it should work and what the evidence says so far. Real entries are loaded privately by the owner.',
    updated: '2026-12-31', order: 1,
  },
  {
    id: 'example-edge-b', name: 'Example edge B', stage: 'testing', tier: 1,
    headline: 'Stand-in entry: a candidate being tested.',
    explainer: 'A stand-in example for a candidate under test. It has a measured inefficiency (tier 1) but no tradable edge yet. The test plan was written down before any result was looked at.',
    updated: '2026-12-31', order: 2,
  },
  {
    id: 'example-edge-c', name: 'Example edge C', stage: 'idea', tier: 0,
    headline: 'Stand-in entry: an idea not yet tested.',
    explainer: 'A stand-in example for an early idea. Nothing is measured yet, so it has no tier and it does not trade.',
    updated: '2026-12-31', order: 3,
  },
];

const TRADING = [
  {
    id: 'maker', name: 'Bot · Maker', color: 'var(--accent)', stage: 'live', tier: 2,
    headline: 'Posts resting buy orders and holds to settlement',
    explainer: 'The maker strategy places resting buy orders at the best available price and re-quotes each run. Orders that fill are held until the market settles. It adds liquidity instead of taking it, so it only trades when someone else crosses the price.',
  },
  {
    id: 'arb', name: 'Bot · Arb', color: 'var(--chart2)', stage: 'live', tier: 2,
    headline: 'Buys complete sets of a market when the prices sum below 100',
    explainer: 'The arbitrage strategy looks for markets whose outcomes together cost less than the payout of one winning outcome. When it finds one it buys the full set, so the result does not depend on which outcome wins.',
  },
];

const STAGES = ['idea', 'registered', 'testing', 'candidate', 'confirmed', 'live_small', 'live', 'parked', 'retired'];

/** The reply for GET /api/catalog: [status, body]. `scenario` is the mock's Set of scenario names. */
export function catalogReply(scenario) {
  if (scenario.has('catalog-down')) return [500, { detail: 'mock catalog failure' }];
  if (scenario.has('catalog-missing')) return [404, { detail: 'Not Found' }];
  const entries = scenario.has('catalog-empty') ? [] : ENTRIES;
  return [200, { entries, trading: TRADING, stages: STAGES, updated: '2026-12-31' }];
}
