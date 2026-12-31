import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, renderHook, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import PlaceholderCard from '../components/PlaceholderCard.jsx';
import useCatalog from '../hooks/useCatalog.js';
import { setToken } from '../services/api.js';
import { groupByStage, normalizeCatalog, pipelineRows, upcomingEntries } from '../utils/catalog.js';
import { renderApp, stubApi, STATUS } from './helpers.jsx';

// Strategy catalog (read-only): the useCatalog hook, PlaceholderCard, the Coming up section on the Strategies hub,
// the Research Pipeline page and the explainer on a strategy overview. Stand-in entries only.

const entry = (o) => ({ name: 'Idea', stage: 'idea', tier: 0, headline: 'h', explainer: 'e', updated: '2026-12-31', order: 1, ...o });
const CATALOG = {
  entries: [
    entry({ id: 'example-edge-a', name: 'Example edge A', stage: 'live', tier: 2, headline: 'A running one.', explainer: 'Explains A.' }),
    entry({ id: 'example-edge-b', name: 'Example edge B', stage: 'testing', tier: 1, headline: 'Under test.', explainer: 'Explains B in plain words.' }),
    entry({ id: 'example-edge-c', name: 'Example edge C', stage: 'idea', tier: 0, headline: 'Not tested yet.', explainer: 'Explains C.' }),
    entry({ id: 'example-edge-d', name: 'Example edge D', stage: 'retired', tier: 1, headline: 'Shelved.', explainer: 'Explains D.' }),
  ],
  trading: [
    { id: 'maker', name: 'Bot · Maker', color: 'var(--accent)', stage: 'live', tier: 2, headline: 'Posts resting buy orders and holds to settlement', explainer: 'The maker explainer paragraph.' },
    { id: 'arb', name: 'Bot · Arb', color: 'var(--chart2)', stage: 'live', tier: 2, headline: 'Buys complete sets', explainer: 'The arbitrage explainer paragraph.' },
  ],
  stages: ['idea', 'registered', 'testing', 'candidate', 'confirmed', 'live_small', 'live', 'parked', 'retired'],
  updated: '2026-12-31',
};
const RUNNING = { ...STATUS, desired: 'running', kill_switch: false, mode: 'demo', last_run_at: new Date(Date.now() - 4 * 60000).toISOString(), arb: { state: 'demo' } };
const routes = (extra = {}) => ({
  'GET /api/status': RUNNING,
  'GET /api/analytics/ledger': { env: 'demo', strategies: [], settled_by_strategy: [] },
  'GET /api/account/positions': [200, []],
  'GET /api/markets': { markets: [] },
  'GET /api/catalog': CATALOG,
  ...extra,
});

beforeEach(() => {
  sessionStorage.clear();
  setToken('tok');
});
afterEach(() => vi.unstubAllGlobals());

describe('catalog helpers', () => {
  it('normalizes a missing or odd body to empty arrays and the default stage order', () => {
    expect(normalizeCatalog(null)).toMatchObject({ entries: [], trading: [], stages: expect.arrayContaining(['idea', 'retired']) });
    expect(normalizeCatalog({ entries: 'x', trading: [null, { id: 'maker' }] }).trading).toEqual([{ id: 'maker' }]);
  });

  it('upcoming leaves out live, parked and retired entries and ids that are real strategies', () => {
    const c = normalizeCatalog({ ...CATALOG, entries: [...CATALOG.entries, entry({ id: 'maker', stage: 'testing' })] });
    expect(upcomingEntries(c).map((e) => e.id)).toEqual(['example-edge-b', 'example-edge-c']);
  });

  it('groups rows by stage in enum order and adds the trading strategies once', () => {
    const c = normalizeCatalog(CATALOG);
    const rows = pipelineRows(c, (id) => `/strategies/${id}`, (n) => n.replace(/^Bot · /, ''));
    expect(rows.map((r) => r.id)).toEqual(['example-edge-a', 'example-edge-b', 'example-edge-c', 'example-edge-d', 'maker', 'arb']);
    expect(rows.find((r) => r.id === 'maker')).toMatchObject({ name: 'Maker', to: '/strategies/maker' });
    expect(groupByStage(rows, c.stages).map((g) => [g.stage, g.rows.length])).toEqual([['idea', 1], ['testing', 1], ['live', 3], ['retired', 1]]);
  });
});

describe('useCatalog', () => {
  it('loads and returns arrays', async () => {
    stubApi({ 'GET /api/catalog': CATALOG });
    const r = renderHook(() => useCatalog());
    await waitFor(() => expect(r.result.current.loaded).toBe(true));
    expect(r.result.current.entries).toHaveLength(4);
    expect(r.result.current.trading.map((t) => t.id)).toEqual(['maker', 'arb']);
    expect(r.result.current.error).toBeNull();
  });

  it('a failed load gives empty arrays and an error, never a throw', async () => {
    stubApi({ 'GET /api/catalog': [500, { detail: 'boom' }] });
    const r = renderHook(() => useCatalog());
    await waitFor(() => expect(r.result.current.error).not.toBeNull());
    expect(r.result.current).toMatchObject({ entries: [], trading: [], loaded: false, unavailable: false });
  });

  it('an older server with no catalog route (404) is "unavailable", not an error', async () => {
    stubApi({ 'GET /api/catalog': [404, { detail: 'Not Found' }] });
    const r = renderHook(() => useCatalog());
    await waitFor(() => expect(r.result.current.unavailable).toBe(true));
    expect(r.result.current.error).toBeNull();
    expect(r.result.current.entries).toEqual([]);
  });
});

describe('PlaceholderCard', () => {
  it('shows name, stage chip, tier mark and headline, with no link and no controls', () => {
    render(
      <MemoryRouter>
        <PlaceholderCard entry={CATALOG.entries[1]} />
      </MemoryRouter>,
    );
    const card = screen.getByTestId('placeholder-example-edge-b');
    expect(card).toHaveTextContent('Example edge B');
    expect(within(card).getByTestId('stage-chip')).toHaveTextContent('Testing');
    expect(within(card).getByTestId('tier-mark')).toHaveTextContent('Tier 1');
    expect(card).toHaveTextContent('Under test.');
    expect(within(card).queryByRole('link')).toBeNull();
    expect(within(card).queryByRole('button')).toBeNull();
    expect(within(card).queryByRole('switch')).toBeNull();
  });
});

describe('Strategies hub: Coming up', () => {
  it('shows upcoming placeholders under the real cards, a stage chip on each real card, and the pipeline row', async () => {
    stubApi(routes());
    renderApp('/strategies');
    const coming = await screen.findByTestId('coming-up');
    expect(within(coming).getByTestId('placeholder-example-edge-b')).toBeInTheDocument();
    expect(within(coming).getByTestId('placeholder-example-edge-c')).toBeInTheDocument();
    expect(within(coming).queryByTestId('placeholder-example-edge-a')).toBeNull(); // live: not "coming up"
    expect(within(coming).queryByTestId('placeholder-example-edge-d')).toBeNull(); // retired
    const maker = screen.getByTestId('strategy-card-maker');
    expect(maker).toHaveTextContent('Demo running'); // the run-state chip stays
    expect(within(maker).getByTestId('stage-chip')).toHaveTextContent('Live');
    expect(screen.getByTestId('pipeline-link')).toHaveAttribute('href', '/strategies/pipeline');
    expect(screen.queryByRole('switch')).toBeNull();
  });

  it('a failed catalog leaves the real cards alone and shows one line with Retry', async () => {
    const user = userEvent.setup();
    let fail = true;
    stubApi(routes({ 'GET /api/catalog': () => (fail ? [500, { detail: 'boom' }] : CATALOG) }));
    renderApp('/strategies');
    expect(await screen.findByTestId('catalog-degraded')).toHaveTextContent("Couldn't load the upcoming strategies");
    expect(screen.getByTestId('strategy-card-maker')).toBeInTheDocument();
    expect(screen.getByTestId('strategy-card-arb')).toBeInTheDocument();
    expect(screen.queryByTestId('hub-degraded')).toBeNull();
    expect(screen.getByTestId('pipeline-link')).toBeInTheDocument();
    fail = false;
    await user.click(within(screen.getByTestId('catalog-degraded')).getByRole('button', { name: 'Retry' }));
    expect(await screen.findByTestId('placeholder-example-edge-b')).toBeInTheDocument();
  });

  it('a server without the catalog route shows no Coming up section at all', async () => {
    stubApi(routes({ 'GET /api/catalog': [404, { detail: 'Not Found' }] }));
    renderApp('/strategies');
    expect(await screen.findByTestId('strategy-card-maker')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByTestId('stage-chip')).toBeNull());
    expect(screen.queryByTestId('coming-up')).toBeNull();
    expect(screen.queryByTestId('catalog-degraded')).toBeNull();
  });

  it('an empty catalog shows the empty line', async () => {
    stubApi(routes({ 'GET /api/catalog': { ...CATALOG, entries: [] } }));
    renderApp('/strategies');
    expect(await screen.findByText('No upcoming strategies yet')).toBeInTheDocument();
  });
});

describe('Research pipeline page', () => {
  it('groups entries by stage in order with counts, expands an explainer on tap and explains the words', async () => {
    const user = userEvent.setup();
    stubApi(routes());
    renderApp('/strategies/pipeline');
    expect(await screen.findByRole('heading', { level: 1, name: 'Research Pipeline' })).toBeInTheDocument();
    const groups = await screen.findAllByTestId(/^pipe-group-/);
    expect(groups.map((g) => g.getAttribute('data-testid'))).toEqual([
      'pipe-group-idea', 'pipe-group-testing', 'pipe-group-live', 'pipe-group-retired',
    ]);
    expect(within(groups[2]).getByRole('heading', { level: 2 })).toHaveTextContent('Live 3'); // A + Maker + Arbitrage
    const rowB = screen.getByTestId('pipe-row-example-edge-b');
    expect(rowB).toHaveTextContent('Example edge B');
    expect(rowB).toHaveTextContent('Under test.');
    expect(screen.queryByText('Explains B in plain words.')).toBeNull();
    const toggle = within(rowB).getByRole('button');
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await user.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByText('Explains B in plain words.')).toBeInTheDocument();
    await user.click(toggle);
    expect(screen.queryByText('Explains B in plain words.')).toBeNull();
    // A trading strategy row links to its page once opened.
    await user.click(within(screen.getByTestId('pipe-row-maker')).getByRole('button'));
    expect(screen.getByRole('link', { name: 'Open the strategy page' })).toHaveAttribute('href', '/strategies/maker');
    const legend = screen.getByTestId('pipe-legend');
    expect(legend).toHaveTextContent('Written down. Nothing is measured yet.');
    expect(legend).toHaveTextContent('A tradable edge');
    // Read-only: inside the page, the only buttons are the row toggles (the header Stop is outside it).
    const page = screen.getByTestId('pipe-groups');
    for (const b of within(page).getAllByRole('button')) expect(b).toHaveAttribute('aria-expanded');
    expect(screen.queryByRole('switch')).toBeNull();
  });

  it('a failed catalog shows an error with Retry, not a crash', async () => {
    stubApi(routes({ 'GET /api/catalog': [500, { detail: 'boom' }] }));
    renderApp('/strategies/pipeline');
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
  });

  it('is linked from More', async () => {
    stubApi(routes());
    renderApp('/more');
    expect(await screen.findByRole('link', { name: /Research Pipeline/ })).toHaveAttribute('href', '/strategies/pipeline');
  });
});

describe('Strategy overview explainer', () => {
  it('shows the plain-words paragraph for Maker and Arbitrage from the catalog', async () => {
    stubApi(routes());
    const { unmount } = renderApp('/strategies/maker');
    expect(await screen.findByTestId('strategy-explainer')).toHaveTextContent('The maker explainer paragraph.');
    unmount();
    renderApp('/strategies/arb');
    expect(await screen.findByTestId('strategy-explainer')).toHaveTextContent('The arbitrage explainer paragraph.');
  });

  it('leaves the paragraph out when the catalog cannot be read', async () => {
    stubApi(routes({ 'GET /api/catalog': [500, { detail: 'boom' }] }));
    renderApp('/strategies/maker');
    expect(await screen.findByTestId('strategy-overview')).toBeInTheDocument();
    expect(screen.queryByTestId('strategy-explainer')).toBeNull();
  });
});
