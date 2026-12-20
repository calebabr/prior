import '../styles/breaker.css';

/** Amber notice from status.write_report.shard_short: bids were limited by the cash in their market group. */
export default function ShardShortNotice({ report }) {
  const short = report && report.shard_short;
  if (!short) return null;
  return (
    <div className="breaker-banner breaker-warn" role="status" data-testid="shard-short">
      <div className="breaker-text">
        <strong className="breaker-title">Not enough cash for some markets</strong>
        <span className="breaker-sub">
          A bid needed ${Number(short.need).toFixed(2)} and its market group had ${Number(short.have).toFixed(2)}. Kalshi
          keeps cash for each group separately, so money held for other markets cannot be used until it is moved.
        </span>
      </div>
    </div>
  );
}
