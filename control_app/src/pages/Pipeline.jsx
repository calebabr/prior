import { useId, useState } from 'react';
import { Link } from 'react-router-dom';
import Chip from '../components/Chip.jsx';
import Empty from '../components/Empty.jsx';
import Skeleton from '../components/Skeleton.jsx';
import { IconChevron } from '../components/Icons.jsx';
import { ErrorNotice } from '../components/Notices.jsx';
import { StageChip, TierMark } from '../components/StageChip.jsx';
import useCatalog from '../hooks/useCatalog.js';
import { strategyShortName } from '../utils/format.js';
import { STAGE_HELP, STAGE_ORDER, TIER_HELP, groupByStage, pipelineRows, stageLabel, tierName } from '../utils/catalog.js';
import { STRATEGY_PAGES, strategyPath } from '../utils/routes.js';
import '../styles/catalog.css';

function Row({ row }) {
  const [open, setOpen] = useState(false);
  const bodyId = `${useId()}-body`;
  return (
    <li className={`pipe-row ${open ? 'is-open' : ''}`} data-testid={`pipe-row-${row.id}`}>
      <button type="button" className="pipe-toggle" onClick={() => setOpen((o) => !o)} aria-expanded={open} aria-controls={bodyId}>
        <span className="pipe-main">
          <span className="pipe-line">
            <span className="pipe-name">{row.name}</span>
            <StageChip stage={row.stage} />
            <TierMark tier={row.tier} />
          </span>
          {row.headline && <span className="pipe-headline">{row.headline}</span>}
        </span>
        <span className="pipe-chevron" aria-hidden="true">
          <IconChevron />
        </span>
      </button>
      {open && (
        <div className="pipe-body" id={bodyId}>
          <p className="pipe-explainer">{row.explainer || 'No write-up yet.'}</p>
          {row.to && (
            <Link to={row.to} className="pipe-link">
              Open the strategy page
            </Link>
          )}
        </div>
      )}
    </li>
  );
}

function Legend({ stages }) {
  return (
    <section className="pipe-legend" aria-labelledby="pipe-legend-title" data-testid="pipe-legend">
      <h2 className="hub-section-title" id="pipe-legend-title">
        What the words mean
      </h2>
      <dl className="pipe-defs">
        {stages.map((s) => (
          <div key={s} className="pipe-def">
            <dt>
              <Chip tone="muted">{stageLabel(s)}</Chip>
            </dt>
            <dd>{STAGE_HELP[s] || ''}</dd>
          </div>
        ))}
      </dl>
      <dl className="pipe-defs">
        {[0, 1, 2].map((t) => (
          <div key={t} className="pipe-def">
            <dt>
              <span className="tier-mark">{tierName(t)}</span>
            </dt>
            <dd>{TIER_HELP[t]}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}

/**
 * Research pipeline (/strategies/pipeline): every strategy idea grouped by where it stands, in pipeline order, with
 * counts. Tap a row to read its explainer. Read-only: no switch, no button that changes anything.
 */
export default function Pipeline() {
  const catalog = useCatalog();
  const rows = pipelineRows(catalog, strategyPath, (name, id) => STRATEGY_PAGES[id] || strategyShortName(name));
  const groups = groupByStage(rows, catalog.stages.length ? catalog.stages : STAGE_ORDER);
  const first = catalog.loading && !catalog.loaded;
  return (
    <div className="page">
      <div className="page-head">
        <h1>Research Pipeline</h1>
      </div>
      <p className="hint pipe-intro">
        Where each strategy idea stands, from a written-down idea to one that trades. Nothing on this page changes trading.
      </p>
      <ErrorNotice error={catalog.error} onRetry={catalog.reload} />
      {first ? (
        <Skeleton rows={3} label="Loading the pipeline" />
      ) : groups.length === 0 ? (
        !catalog.error && <Empty what="No strategy ideas yet" why="Ideas added to the catalog appear here, grouped by stage." compact />
      ) : (
        <div data-testid="pipe-groups">
          {groups.map((g) => (
            <section key={g.stage} className="pipe-group" aria-labelledby={`pipe-g-${g.stage}`} data-testid={`pipe-group-${g.stage}`}>
              <h2 className="hub-section-title" id={`pipe-g-${g.stage}`}>
                {stageLabel(g.stage)} <span className="pipe-count num">{g.rows.length}</span>
              </h2>
              <ul className="pipe-list">
                {g.rows.map((r) => (
                  <Row key={r.id} row={r} />
                ))}
              </ul>
            </section>
          ))}
        </div>
      )}
      <Legend stages={catalog.stages.length ? catalog.stages : STAGE_ORDER} />
    </div>
  );
}
