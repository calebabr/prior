import Chip from './Chip.jsx';
import { STAGE_HELP, TIER_HELP, stageLabel, stageTone, tierName } from '../utils/catalog.js';
import '../styles/catalog.css';

/**
 * A strategy's stage in the catalog (idea ... live) as a read-only chip. The word is always shown; the tooltip
 * says what the stage means. Demo is a mode, not a stage, so it never appears here.
 *   <StageChip stage="testing" />
 */
export function StageChip({ stage }) {
  return (
    <Chip tone={stageTone(stage)} title={`Stage: ${STAGE_HELP[stage] || stageLabel(stage)}`}>
      <span data-testid="stage-chip">{stageLabel(stage)}</span>
    </Chip>
  );
}

/** Small text mark for a tier: "Tier 1" / "Tier 2" / "No tier", with the plain meaning as its tooltip. */
export function TierMark({ tier }) {
  const t = Number.isInteger(tier) ? tier : 0;
  return (
    <span className="tier-mark" title={`${tierName(t)}: ${TIER_HELP[t] || ''}`.trim()} data-testid="tier-mark">
      {tierName(t)}
    </span>
  );
}
