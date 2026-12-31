import { StageChip, TierMark } from './StageChip.jsx';
import '../styles/catalog.css';

/**
 * A strategy that does not trade yet (an idea or a candidate): a dashed card with its name, stage chip, tier mark
 * and one-line headline. No link and no controls on purpose: there is nothing to run or change.
 *   <PlaceholderCard entry={{ id, name, stage, tier, headline }} />
 */
export default function PlaceholderCard({ entry }) {
  return (
    <article className="placeholder-card" data-testid={`placeholder-${entry.id}`}>
      <div className="placeholder-head">
        <h3 className="placeholder-name">{entry.name}</h3>
        <div className="placeholder-chips">
          <StageChip stage={entry.stage} />
          <TierMark tier={entry.tier} />
        </div>
      </div>
      {entry.headline && <p className="placeholder-headline">{entry.headline}</p>}
    </article>
  );
}
