"""Realised P&L from Kalshi fills + settlements (read-only; mirrors maker_monitor.fill_rows' per-fill math).

A fill's P&L is booked when its market settles: count x (win - price) - fee, where win is 1 if the market's
result equals the side bought. Windows (d7 / d30) are by settlement time. Maker fills (is_taker false) are the
maker strategy; taker fills are the arbitrage legs (and any manual taker trades, which can't be told apart).
"""
from __future__ import annotations

import logging
import math
import re
import zoneinfo
from datetime import datetime, time, timedelta, timezone, tzinfo
from functools import lru_cache
from typing import Iterable

log = logging.getLogger("control_api.pnl")

# A single fill above this many contracts is not a real Kalshi value: it is read as an unknown count (fail closed).
MAX_FILL_COUNT = 1_000_000.0

# ---- viewer time zone (Today's P&L day boundary). Storage, settlements and everything else stay UTC; only the
# "since local midnight" instant is computed in the viewer's zone. Anything unknown or malformed means UTC.
TZ_MAX_LEN = 64
_TZ_RE = re.compile(r"^[A-Za-z0-9_+\-]+(?:/[A-Za-z0-9_+\-]+){0,2}$")


@lru_cache(maxsize=1)
def _known_zones() -> frozenset[str]:
    try:
        return frozenset(zoneinfo.available_timezones())
    except Exception:  # noqa: BLE001   (no tz database on this host: everything falls back to UTC)
        return frozenset()


def resolve_tz(name) -> tuple[tzinfo, str]:
    """(tzinfo, canonical name) for an IANA zone name from the client; (UTC, "UTC") for anything missing, too long,
    malformed or not in the tz database. Never raises. The returned name is always a validated database key (or
    "UTC"), so it is safe to use in a cache key."""
    if isinstance(name, str) and 0 < len(name) <= TZ_MAX_LEN and _TZ_RE.fullmatch(name) and name in _known_zones():
        try:
            return zoneinfo.ZoneInfo(name), name
        except Exception:  # noqa: BLE001
            pass
    return timezone.utc, "UTC"


def local_midnight_utc(now: datetime, tz: tzinfo) -> datetime:
    """The first instant of `now`'s calendar day in `tz`, as an aware UTC datetime. DST-safe: on a fall-back day the
    first occurrence of 00:00 is used; where DST skips midnight the day starts at the first real instant."""
    local = now.astimezone(tz)
    start = datetime.combine(local.date(), time.min, tzinfo=tz).astimezone(timezone.utc)
    for _ in range(16):                     # midnight does not exist (a gap): step to the first instant of the day
        if start.astimezone(tz).date() >= local.date():
            break
        start += timedelta(minutes=15)
    return start


def _f(v) -> float | None:
    """A finite float, else None. float() accepts "inf" / "nan" strings: those are never a usable number here."""
    if isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return x if math.isfinite(x) else None


def fill_side(f: dict) -> str | None:
    s = f.get("outcome_side") or f.get("side")
    return s if s in ("yes", "no") else None


def fill_price(f: dict, side: str) -> float | None:
    p = _f(f.get(f"{side}_price_dollars"))
    if p is None:
        cents = _f(f.get(f"{side}_price"))
        p = cents / 100.0 if cents is not None else None
    return p


def fill_count_checked(f: dict) -> float | None:
    """Contracts in one Kalshi fill: count_fp (fixed-point string) else count. 0.0 when neither is given; None when
    the given value is unusable (not a number, NaN, inf, negative or above MAX_FILL_COUNT). Fail closed: an unusable
    count is unknown, never read as a full fill."""
    raw = f.get("count_fp")
    if raw is None or raw == "":
        raw = f.get("count")
    if raw is None or raw == "":
        return 0.0
    c = _f(raw)
    if c is None or c < 0 or c > MAX_FILL_COUNT:
        return None
    return c


def fill_count(f: dict) -> float:
    """fill_count_checked with an unusable count read as 0 contracts (logged, without the raw value)."""
    c = fill_count_checked(f)
    if c is None:
        log.warning("fill %s: unusable contract count, read as unknown (0)",
                    str(f.get("fill_id") or f.get("trade_id") or "?")[:64])
        return 0.0
    return c


def fill_pnl(f: dict, result: str) -> float | None:
    side = fill_side(f)
    if side is None or result not in ("yes", "no"):
        return None
    price = fill_price(f, side)
    if price is None:
        return None
    fee = _f(f.get("fee_cost")) or 0.0
    win = 1.0 if result == side else 0.0
    return fill_count(f) * (win - price) - fee


def _booked(fills: Iterable[dict], env: str | None):
    """(fills of `env` (a fill with no env counts as any env), their ExitBook). The match runs on every fill of the
    env, bot and owner alike, so an owner sale finds the lots it closed (services/exits.py)."""
    from . import exits
    fl = [f for f in fills if isinstance(f, dict) and not (env and f.get("env") and f.get("env") != env)]
    return fl, exits.match_exits(fl)


def _results(settlements: Iterable[dict], *, need_ts: bool, since: datetime | None = None,
             until: datetime | None = None) -> dict:
    """ticker -> (result, settle time or None). need_ts keeps only settlements with a time inside [since, until)."""
    res: dict = {}
    for s in settlements:
        t, r, ts = s.get("ticker"), s.get("market_result") or s.get("result"), s.get("ts")
        if not t or r not in ("yes", "no"):
            continue
        ts = ts if isinstance(ts, datetime) else None
        if need_ts and (ts is None or (since is not None and ts < since) or (until is not None and ts >= until)):
            continue
        res[t] = (r, ts)
    return res


def _fill_total(book, f: dict, st) -> float | None:
    """Every money booking of one fill summed (fill-date views); None when it has none yet."""
    bks = book.bookings(f, st)
    return sum(b.pnl for b in bks) if bks else None


def _key(src: str, strat: str | None) -> str:
    return "you" if src == "you" else (strat or "maker")


def windows(fills: Iterable[dict], settlements: Iterable[dict], now: datetime, *, taker: bool = False,
            env: str | None = None) -> dict | None:
    """{d7, d30, settled_fills} or None if no bot fill of that kind booked P&L in the last 30 days. Money view
    (services/exits.py): a fill's P&L is booked when its market settles, and the contracts the owner sold early are
    booked at the sale. settled_fills = fills with a booking in the 30 days."""
    from .strategies import fill_label
    res = _results(settlements, need_ts=True)
    fl, book = _booked(fills, env)
    d7 = d30 = 0.0
    n = 0
    lo7, lo30 = now - timedelta(days=7), now - timedelta(days=30)
    want = "arb" if taker else "maker"
    for f in fl:
        src, strat = fill_label(f)                 # manual trades ("you") are never a bot statistic (Y1)
        if src != "bot" or strat != want:
            continue
        hit = False
        for b in book.bookings(f, res.get(f.get("ticker") or f.get("market_ticker"))):
            if b.ts is None or b.ts < lo30:
                continue
            hit = True
            d30 += b.pnl
            if b.ts >= lo7:
                d7 += b.pnl
        n += hit
    return {"d7": round(d7, 2), "d30": round(d30, 2), "settled_fills": n} if n else None


def windows_by_fill(fills: Iterable[dict], settlements: Iterable[dict], *, lo7: datetime, lo30: datetime,
                    hi: datetime | None, taker: bool = False, env: str | None = None) -> dict:
    """Period-aware rolling windows: {d7, d30, settled_fills}, attributed by FILL date exactly as the period summary
    does. d7 = P&L of fills filled in [lo7, hi), d30 = fills filled in [lo30, hi); a fill counts once it has booked
    P&L (its market settled, or the owner sold it early), whenever that happened. d7 / d30 / settled_fills are
    None / None / 0 when no such fill falls in the 30-day window. Manual trades are never a bot statistic."""
    from .strategies import fill_label
    res = _results(settlements, need_ts=False)
    fl, book = _booked(fills, env)
    d7 = d30 = 0.0
    n = n7 = 0
    want = "arb" if taker else "maker"
    for f in fl:
        src, strat = fill_label(f)
        if src != "bot" or strat != want:
            continue
        ts = f.get("ts")
        if not isinstance(ts, datetime):
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=lo30.tzinfo)
        if ts < lo30 or (hi is not None and ts >= hi):
            continue
        p = _fill_total(book, f, res.get(f.get("ticker") or f.get("market_ticker")))
        if p is None:
            continue
        n += 1
        d30 += p
        if ts >= lo7:
            n7 += 1
            d7 += p
    if not n:
        return {"d7": None, "d30": None, "settled_fills": 0}
    return {"d7": round(d7, 2) if n7 else None, "d30": round(d30, 2), "settled_fills": n}


def realised_by_source(fills: Iterable[dict], settlements: Iterable[dict], *, since: datetime,
                       until: datetime | None = None, env: str | None = None,
                       fill_window: tuple[datetime | None, datetime | None] | None = None) -> dict:
    """Realised P&L booked in [since, until), split by strategy and 'you':
    {maker: n|None, arb: n|None, you: n|None, total: n|None, bot: n|None, settled_fills: int}. Money view: a fill's
    P&L is booked when its market settles; contracts the owner sold early are booked at the sale, on the row (so the
    source / strategy) that held them (services/exits.py). `fill_window` counts only fills FILLED inside it (the
    match still sees every fill given). A bucket with nothing booked is None; total = sum of the non-None buckets
    (None if all are None); bot = maker + arb + ..."""
    from .strategies import fill_label
    res = _results(settlements, need_ts=True, since=since, until=until)
    fl, book = _booked(fills, env)
    if fill_window is not None:
        from .periods import in_window
        fl = [f for f in fl if in_window(f.get("ts"), fill_window[0], fill_window[1])]
    sums: dict[str, float] = {}
    n = 0
    for f in fl:
        hit = False
        for b in book.bookings(f, res.get(f.get("ticker") or f.get("market_ticker"))):
            if b.kind == "exit" and (b.ts is None or b.ts < since or (until is not None and b.ts >= until)):
                continue
            k = _key(*fill_label(f))
            sums[k] = sums.get(k, 0.0) + b.pnl
            hit = True
        n += hit
    return _package(sums, n)


def _package(sums: dict[str, float], n: int) -> dict:
    from .strategies import bucket_ids
    out: dict = {k: (round(sums[k], 2) if k in sums else None) for k in bucket_ids()}
    for k in sums:                                  # a strategy id no longer in the registry still counts
        out.setdefault(k, round(sums[k], 2))
    bot = [v for k, v in sums.items() if k != "you"]
    out["bot"] = round(sum(bot), 2) if bot else None
    out["total"] = round(sum(sums.values()), 2) if sums else None
    out["settled_fills"] = n
    return out


def realised_for_fills(fills: Iterable[dict], settlements: Iterable[dict], *, env: str | None = None) -> dict:
    """Same output as realised_by_source, but attributed by FILL date: the caller passes only the fills that belong
    to the window (a period), and a fill counts once its market has a yes/no settlement whenever that happened.
    A fill's P&L follows the fill, not the settlement date (Sprint 2A-1 period attribution). Money view: a fill
    counts once it has booked P&L (settled, or sold early by the owner; services/exits.py)."""
    from .strategies import fill_label
    res = _results(settlements, need_ts=False)
    fl, book = _booked(fills, env)
    sums: dict[str, float] = {}
    n = 0
    for f in fl:
        p = _fill_total(book, f, res.get(f.get("ticker") or f.get("market_ticker")))
        if p is None:
            continue
        k = _key(*fill_label(f))
        sums[k] = sums.get(k, 0.0) + p
        n += 1
    return _package(sums, n)


FILL_FIELDS = ("fill_id", "ts", "ticker", "market_ticker", "side", "outcome_side", "yes_price_dollars",
               "no_price_dollars", "yes_price", "no_price", "count_fp", "count", "fee_cost", "is_taker", "env",
               "order_id", "source", "strategy", "action")


FILL_LOOKBACK = timedelta(days=35)


PROBE_FIELDS = ("source", "env")
PROBE_LIMIT = 20000


async def owner_fills_in(store, since: datetime, until: datetime | None = None, env: str | None = None) -> bool:
    """True when the owner ("you") has a fill in [since, until) (of `env`; a fill without env counts as any env).
    One bounded read projected to two fields, used only when nothing settled in a window, to decide whether an
    early exit could have booked there. Never raises: a failed read is False (today's figures)."""
    try:
        rows = await store.list_fills(since=since, until=until, limit=PROBE_LIMIT, fields=PROBE_FIELDS)
    except Exception as e:  # noqa: BLE001
        log.warning("early-exit probe failed: %s", type(e).__name__)
        return False
    return any(isinstance(f, dict) and f.get("source") == "you" and not (env and f.get("env") and f.get("env") != env)
               for f in rows)


async def by_source_since(store, since: datetime, *, env: str | None = None, until: datetime | None = None,
                          fill_window: tuple[datetime | None, datetime | None] | None = None
                          ) -> tuple[dict, list[dict], list[dict]]:
    """(realised_by_source, settlements, fills) for markets settled since `since`. Bounded, projected reads.
    `fill_window=(start, end)` (a period, Sprint 2A-2) keeps only fills FILLED in [start, end): the settlement time
    still picks the markets, the fill date picks which fills belong. Default None = unchanged.
    Raises on store errors (callers wrap it)."""
    settlements = await store.list_settlements(since=since, limit=20000,
                                               fields=("ticker", "market_result", "result", "ts"))
    if not settlements:
        # nothing settled: only an owner's early sale can book P&L here (services/exits.py), and its closing fill is
        # an owner fill inside the window. The full read happens only when a small probe finds one; fail soft to
        # today's figures (nothing booked)
        empty = realised_by_source([], [], since=since, until=until, env=env), [], []
        if not await owner_fills_in(store, since, until, env):
            return empty
        try:
            fills = await store.list_fills(since=since - FILL_LOOKBACK, limit=50000, fields=FILL_FIELDS)
        except Exception as e:  # noqa: BLE001
            log.warning("early-exit fill read failed: %s", type(e).__name__)
            return empty
    else:
        fills = await store.list_fills(since=since - FILL_LOOKBACK, limit=50000, fields=FILL_FIELDS)
    out = realised_by_source(fills, settlements, since=since, until=until, env=env, fill_window=fill_window)
    if fill_window is not None:
        from .periods import in_window
        fills = [f for f in fills if in_window(f.get("ts"), fill_window[0], fill_window[1])]
    return out, settlements, fills


async def by_source_for_fills(store, since: datetime, until: datetime | None = None, *,
                              env: str | None = None) -> dict:
    """Realised P&L by source of the fills filled in [since, until), whenever their markets settled. Bounded,
    projected reads. Raises on store errors (callers wrap it)."""
    fills = await store.list_fills(since=since, until=until, limit=50000, fields=FILL_FIELDS)
    if not fills:
        return realised_for_fills([], [], env=env)
    settlements = await store.list_settlements(since=since, limit=20000,
                                               fields=("ticker", "market_result", "result", "ts"))
    return realised_for_fills(fills, settlements, env=env)


async def compute(store, now: datetime, *, taker: bool = False, env: str | None = None) -> dict | None:
    """P&L windows from the store. Raises on store errors (callers wrap it)."""
    settlements = await store.list_settlements(since=now - timedelta(days=30), limit=100000)
    if not settlements and not await owner_fills_in(store, now - timedelta(days=30), None, env):
        return None                                   # nothing settled and no owner fill: nothing can be booked
    fills = await store.list_fills(since=now - timedelta(days=60), limit=100000)
    return windows(fills, settlements, now, taker=taker, env=env)


async def compute_by_fill(store, lo7: datetime, lo30: datetime, hi: datetime | None, *, taker: bool = False,
                          env: str | None = None) -> dict:
    """windows_by_fill() fed from the store (fills filled in [lo30, hi), settlements since lo30). Raises on store
    errors (callers wrap it)."""
    fills = await store.list_fills(since=lo30, until=hi, limit=50000, fields=FILL_FIELDS)
    settlements = await store.list_settlements(since=lo30, limit=20000,
                                               fields=("ticker", "market_result", "result", "ts")) if fills else []
    return windows_by_fill(fills, settlements, lo7=lo7, lo30=lo30, hi=hi, taker=taker, env=env)


# Every fill / settlement field windows() reads (fill_label, env, ticker, side, prices, count, fee; fill_id and
# trade_id only for the unusable-count log line). Projecting to these gives windows() the same answer as full docs
# (test_status_pnl_cache) and keeps the read and decode small.
PAIR_FILL_FIELDS = FILL_FIELDS + ("trade_id",)
PAIR_SETTLEMENT_FIELDS = ("ticker", "market_result", "result", "ts")


async def pair_rows(store, now: datetime) -> tuple[list[dict], list[dict]]:
    """The store reads behind compute_pair(): (fills of the last 60 days, settlements of the last 30 days), or
    ([], []) when nothing settled in 30 days and the owner has no fill in them (the fills are then not read; with
    an owner fill an early exit may have booked, so they are). Raises on store errors."""
    settlements = await store.list_settlements(since=now - timedelta(days=30), limit=100000,
                                               fields=PAIR_SETTLEMENT_FIELDS)
    if not settlements and not await owner_fills_in(store, now - timedelta(days=30)):
        return [], []
    fills = await store.list_fills(since=now - timedelta(days=60), limit=100000, fields=PAIR_FILL_FIELDS)
    return fills, settlements


def pair_from_rows(fills: list[dict], settlements: list[dict], now: datetime, *,
                   env: str | None = None) -> tuple[dict | None, dict | None]:
    """The pure CPU half of compute_pair() (safe to run in a worker thread: it only reads its arguments)."""
    if not settlements and not fills:
        return None, None
    return (windows(fills, settlements, now, taker=False, env=env),
            windows(fills, settlements, now, taker=True, env=env))


async def compute_pair(store, now: datetime, *, env: str | None = None) -> tuple[dict | None, dict | None]:
    """(maker, arbitrage) settlement-time windows from ONE pair of store reads (same maths as compute() twice).
    Raises on store errors (callers wrap it)."""
    fills, settlements = await pair_rows(store, now)
    return pair_from_rows(fills, settlements, now, env=env)


async def compute_by_fill_pair(store, lo7: datetime, lo30: datetime, hi: datetime | None, *,
                               env: str | None = None) -> tuple[dict, dict]:
    """(maker, arbitrage) fill-date windows from ONE pair of store reads (same maths as compute_by_fill() twice)."""
    fills = await store.list_fills(since=lo30, until=hi, limit=50000, fields=FILL_FIELDS)
    settlements = await store.list_settlements(since=lo30, limit=20000,
                                               fields=("ticker", "market_result", "result", "ts")) if fills else []
    return (windows_by_fill(fills, settlements, lo7=lo7, lo30=lo30, hi=hi, taker=False, env=env),
            windows_by_fill(fills, settlements, lo7=lo7, lo30=lo30, hi=hi, taker=True, env=env))


def combine_windows(*blocks: dict | None) -> dict | None:
    """Sum of d7 / d30 across P&L blocks (maker + arbitrage); a window with no figure in any block stays None.
    None if no block has any figure."""
    out = {}
    for k in ("d7", "d30"):
        vals = [b[k] for b in blocks if isinstance(b, dict) and isinstance(b.get(k), (int, float))]
        out[k] = round(sum(vals), 2) if vals else None
    return out if any(v is not None for v in out.values()) else None
