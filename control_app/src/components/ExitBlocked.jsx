import { countWord } from '../utils/format.js';
import '../styles/exits.css';

/**
 * One line when /api/status lists markets the bot will not rebuy because the owner sold the bot's contracts there.
 * Renders nothing when the list is empty, null or absent (older server). Tap it for the tickers.
 */
export default function ExitBlocked({ tickers }) {
  const list = Array.isArray(tickers) ? tickers.filter((t) => typeof t === 'string' && t) : [];
  if (!list.length) return null;
  return (
    <details className="exit-blocked" data-testid="exit-blocked">
      <summary>
        Not rebuying {list.length} {countWord(list.length, 'market')} you sold
      </summary>
      <ul aria-label="Markets the bot is not rebuying">
        {list.map((t) => (
          <li key={t} className="mono">
            {t}
          </li>
        ))}
      </ul>
      <p className="hint">
        No new bot bid is placed there until the market settles, and resting bot bids are cancelled on the next pass. A
        bid already resting when you sell can still fill before that pass.
      </p>
    </details>
  );
}
