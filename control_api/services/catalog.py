"""Strategy catalog: the read-only list of strategy ideas and where each one stands (idea ... live), plus the bot
strategies that actually trade. Catalog entries live in the store (`list_catalog`); the trading rows come from the
registry in `services.strategies`. Nothing here places orders or changes config; placeholders are never added to
`strategies.STRATEGIES` (that dict drives order/fill attribution and P&L buckets).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from . import strategies as strat

STAGES = ["idea", "registered", "testing", "candidate", "confirmed", "live_small", "live", "parked", "retired"]

# Generic public wording only: no numbers, no research content.
STRATEGY_BLURBS: dict[str, dict] = {
    "maker": {
        "headline": "Posts resting buy orders and holds to settlement",
        "explainer": ("The maker strategy places resting buy orders at the best available price and re-quotes each "
                      "run. Orders that fill are held until the market settles. It adds liquidity instead of taking "
                      "it, so it only trades when someone else crosses the price."),
        "stage": "live", "tier": 2,
    },
    "arb": {
        "headline": "Buys complete sets of a market when the prices sum below 100",
        "explainer": ("The arbitrage strategy looks for markets whose outcomes together cost less than the payout "
                      "of one winning outcome. When it finds one it buys the full set, so the result does not "
                      "depend on which outcome wins."),
        "stage": "live", "tier": 2,
    },
}


def trading_rows() -> list[dict]:
    """One row per bot strategy in the registry: {id, name, color, stage, tier, headline, explainer}."""
    out = []
    for s in strat.registry():
        if s.get("source") != strat.BOT:
            continue
        b = STRATEGY_BLURBS.get(s["id"], {})
        out.append({"id": s["id"], "name": s["name"], "color": s.get("color"),
                    "stage": b.get("stage", "live"), "tier": b.get("tier", 2),
                    "headline": b.get("headline", "A bot strategy"),
                    "explainer": b.get("explainer", "")})
    return out


def _updated(entries: list[dict]) -> str:
    ds = [str(e.get("updated")) for e in entries if e.get("updated")]
    return max(ds) if ds else datetime.now(timezone.utc).isoformat()


async def compose(store: Any) -> dict:
    """{entries, trading, stages, updated}. Raises on a store failure (the route maps it to 503)."""
    entries = [e for e in await store.list_catalog() if isinstance(e, dict)]
    return {"entries": entries, "trading": trading_rows(), "stages": list(STAGES), "updated": _updated(entries)}
