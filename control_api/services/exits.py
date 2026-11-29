"""Early exits: matching the owner's closing fills to the contracts they sold (docs/API.md, "Early exits").

Kalshi V2 fills carry the side a fill GAINS (`outcome_side`), never the side sold, and `action` is not a direction
(the bot buying NO is `action: sell`). So a sale is detected by HOLDINGS: a fill whose outcome side is opposite to
contracts already held in that market closes them (Kalshi nets YES against NO). Selling side S at price p is
recorded by Kalshi as gaining the other side at 1 - p.

Per (env, market ticker), fills are walked in (ts, fill_id) order and holdings are kept as lots (fill_id, source,
strategy, kind, side, remaining count, price, entry fee per contract):

* every opposite fill offsets holdings. An EXIT EVENT is produced only when the closing fill's source is the owner
  ("you"): it consumes the owner's own lots first (oldest first), then bot lots (oldest first). An offset made by a
  bot fill consumes lots (bot first, then owner) and produces no event: it is booked as today (at settlement);
* the unmatched remainder of a fill becomes a new lot;
* exit P&L = n x ((1 - closing price) - lot price) - lot entry fee share - closing fee share, attributed to the
  LOT's source and strategy (the lot's own row) and booked at the closing fill's time.

Invariant (tests/test_exits.py, randomised): per market, exit P&L plus the settlement P&L of the contracts not
matched by an exit equals the per-fill total `pnl.fill_pnl` gives today, fees included. Totals never change; only
when a P&L is booked and whose row it lands on.

Fail safe: a market with any fill that has no `outcome_side` and `action == "sell"` (the legacy shape where `side`
may be the side sold), an unusable side / price / count / time, or a missing or repeated fill id gets NO matching
(today's behaviour, booked at settlement).

Pure functions, no I/O. Research views (win rate, edge, calibration, cells, Scorecard, fill quality, CSV `pnl`)
do not use this module: they stay held-to-settlement.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, NamedTuple

from .. import cpuyield as cy
from . import fillquality as fq
from . import pnl as pnlsvc
from .strategies import BOT, YOU, fill_label

EPS = 1e-9


def fill_key(f: dict) -> str:
    """The id a fill is known by here (fill_id, else trade_id); "" when it has neither."""
    return str(f.get("fill_id") or f.get("trade_id") or "")


def fill_ts(f: dict) -> datetime | None:
    return fq._ts(f.get("ts")) or fq._ts(f.get("created_time"))


def _ticker(f: dict) -> str:
    return str(f.get("ticker") or f.get("market_ticker") or "")


@dataclass(frozen=True)
class ExitEvent:
    ticker: str
    env: str | None
    ts: datetime                    # the closing fill's time (when the exit is booked)
    closing_fill_id: str
    lot_fill_id: str
    source: str                     # the LOT's source ("bot" | "you"): whose P&L this is
    strategy: str | None            # the lot's strategy
    kind: str                       # the lot's kind ("maker" | "taker")
    side: str                       # the side held (and sold)
    count: float
    entry_price: float              # lot price of the held side
    exit_price: float               # sale price of the held side (1 - closing fill's price)
    pnl: float                      # n x (exit - entry) - both fee shares


class Booking(NamedTuple):
    """One money booking of a fill: when, how much, the cost of the contracts it books, and why."""
    ts: datetime | None             # None: a settlement without a usable time (fill-date views only sum it)
    pnl: float
    cost: float
    kind: str                       # "exit" | "settle"


@dataclass
class _Lot:
    fid: str
    source: str
    strategy: str | None
    kind: str
    side: str
    remaining: float
    price: float
    fee_pc: float


@dataclass
class ExitBook:
    """The result of match_exits(). All counts are contracts; keys are fill ids (fill_key)."""
    events: list[ExitEvent] = field(default_factory=list)
    sold: dict[str, float] = field(default_factory=dict)       # lot fill -> contracts closed by owner exits
    closing: dict[str, float] = field(default_factory=dict)    # owner closing fill -> contracts it closed
    offset: dict[str, float] = field(default_factory=dict)     # contracts netted by BOT fills (no event; info)
    by_lot: dict[str, list[ExitEvent]] = field(default_factory=dict)
    by_close: dict[str, list[ExitEvent]] = field(default_factory=dict)
    skipped: set[tuple[str | None, str]] = field(default_factory=set)    # (env, ticker) left unmatched (fail safe)
    holdings: dict[tuple[str | None, str], list[_Lot]] = field(default_factory=dict)   # open lots after all fills

    def matched(self, fid: str) -> float:
        """Contracts of this fill accounted for by an owner exit (as the lot sold or as the closing fill)."""
        return self.sold.get(fid, 0.0) + self.closing.get(fid, 0.0)

    def involved(self, fid: str) -> bool:
        return fid in self.sold or fid in self.closing

    def bookings(self, f: dict, settlement: tuple[str, datetime | None] | None) -> list[Booking]:
        """The money bookings of one fill. `settlement` = (result yes/no, settle time or None) of its market, or
        None while unsettled. A fill with no owner exit gets exactly today's single settlement booking."""
        fid = fill_key(f)
        side = pnlsvc.fill_side(f)
        price = pnlsvc.fill_price(f, side) if side else None
        res = settlement[0] if settlement and settlement[0] in ("yes", "no") else None
        st_ts = settlement[1] if settlement else None
        if not fid or not self.involved(fid) or side is None or price is None:
            p = pnlsvc.fill_pnl(f, res) if res else None
            if p is None:
                return []
            return [Booking(st_ts, p, pnlsvc.fill_count(f) * (price or 0.0), "settle")]
        out = [Booking(e.ts, e.pnl, e.count * e.entry_price, "exit") for e in self.by_lot.get(fid, ())]
        if res is not None:
            count = pnlsvc.fill_count(f)
            fee = pnlsvc._f(f.get("fee_cost")) or 0.0
            m = self.matched(fid)
            rest = max(0.0, count - m)
            fee_rest = fee - (fee / count * m if count > EPS else 0.0)
            if rest > EPS or abs(fee_rest) > EPS:
                win = 1.0 if res == side else 0.0
                out.append(Booking(st_ts, rest * (win - price) - fee_rest, rest * price, "settle"))
        return out

    def rest(self, f: dict) -> float:
        """Contracts of this fill NOT accounted for by an owner exit (they settle as today)."""
        return max(0.0, pnlsvc.fill_count(f) - self.matched(fill_key(f)))

    def exit_view(self, fid: str) -> dict | None:
        """{count, price, ts, pnl} for a lot row whose contracts the owner sold, else None. price = average sale
        price of the held side; ts = the last exit's time."""
        evs = self.by_lot.get(fid)
        if not evs:
            return None
        n = sum(e.count for e in evs)
        if n <= EPS:
            return None
        return {"count": round(n, 2), "price": round(sum(e.count * e.exit_price for e in evs) / n, 4),
                "ts": max(e.ts for e in evs), "pnl": round(sum(e.pnl for e in evs), 2)}

    def closes_view(self, fid: str) -> dict | None:
        """{count, side, price, source} for an owner closing fill, else None. side = the side sold, price = its
        sale price, source = whose lots it closed ("bot" | "you" | "mixed")."""
        evs = self.by_close.get(fid)
        if not evs:
            return None
        n = sum(e.count for e in evs)
        if n <= EPS:
            return None
        srcs = {e.source for e in evs}
        return {"count": round(n, 2), "side": evs[0].side, "price": round(evs[0].exit_price, 4),
                "source": srcs.pop() if len(srcs) == 1 else "mixed"}


def _usable(f: dict) -> tuple[str, str, float, float, datetime] | None:
    """(fid, side, price, count, ts) of a fill matching can use, else None (the market is then left unmatched)."""
    if not f.get("outcome_side") and str(f.get("action") or "") == "sell":
        return None                                   # legacy shape: `side` may be the side SOLD
    fid, side, ts = fill_key(f), pnlsvc.fill_side(f), fill_ts(f)
    if not fid or side is None or ts is None:
        return None
    price = pnlsvc.fill_price(f, side)
    count = pnlsvc.fill_count_checked(f)
    if price is None or count is None or not 0.0 <= price <= 1.0:
        return None
    return fid, side, price, count, ts


def _match_market(env: str | None, ticker: str, rows: list[tuple[dict, tuple]], book: ExitBook) -> None:
    rows.sort(key=lambda x: (x[1][4], x[1][0]))
    lots: dict[str, list[_Lot]] = {"yes": [], "no": []}       # open lots per side, oldest first
    for f, (fid, side, price, count, ts) in rows:
        cy.checkpoint()
        src, sid = fill_label(f)
        kind = "taker" if f.get("is_taker") else "maker"
        fee = pnlsvc._f(f.get("fee_cost")) or 0.0
        fee_pc = fee / count if count > EPS else 0.0
        remaining = count
        other = "no" if side == "yes" else "yes"
        lots[other] = opp = [lot for lot in lots[other] if lot.remaining > EPS]
        if opp and remaining > EPS:
            owner = src == YOU
            first = YOU if owner else BOT
            order = [lot for lot in opp if lot.source == first] + [lot for lot in opp if lot.source != first]
            for lot in order:
                cy.checkpoint()
                if remaining <= EPS:
                    break
                n = min(remaining, lot.remaining)
                lot.remaining -= n
                remaining -= n
                if owner:
                    exit_price = 1.0 - price
                    ev = ExitEvent(ticker=ticker, env=env, ts=ts, closing_fill_id=fid, lot_fill_id=lot.fid,
                                   source=lot.source, strategy=lot.strategy, kind=lot.kind, side=lot.side, count=n,
                                   entry_price=lot.price, exit_price=exit_price,
                                   pnl=n * (exit_price - lot.price) - n * lot.fee_pc - n * fee_pc)
                    book.events.append(ev)
                    book.sold[lot.fid] = book.sold.get(lot.fid, 0.0) + n
                    book.closing[fid] = book.closing.get(fid, 0.0) + n
                    book.by_lot.setdefault(lot.fid, []).append(ev)
                    book.by_close.setdefault(fid, []).append(ev)
                else:
                    book.offset[lot.fid] = book.offset.get(lot.fid, 0.0) + n
                    book.offset[fid] = book.offset.get(fid, 0.0) + n
        if remaining > EPS:
            lots[side].append(_Lot(fid, src, sid, kind, side, remaining, price, fee_pc))
    book.holdings[(env, ticker)] = [lot for s in ("yes", "no") for lot in lots[s] if lot.remaining > EPS]


def match_exits(fills: Iterable[dict], *, holdings: bool = False) -> ExitBook:
    """Match every market's fills (see the module doc). Non-dict items are ignored; a market with any fill that
    matching cannot read is left unmatched (`skipped`).

    Only a market with an owner fill can produce an exit, so by default the others are not walked at all (the money
    views pay for matching only where the owner traded). holdings=True walks every market and fills `holdings`
    (open lots after netting, for position labels)."""
    book = ExitBook()
    groups: dict[tuple[str | None, str], list[dict]] = {}
    owners: set[tuple[str | None, str]] = set()
    for f in fills or ():
        cy.checkpoint()
        if not isinstance(f, dict):
            continue
        t = _ticker(f)
        if not t:
            continue
        key = (f.get("env") or None, t)
        groups.setdefault(key, []).append(f)
        if f.get("source") == YOU:                        # fill_label: only a stored "you" label is the owner
            owners.add(key)
    for key, fs in groups.items():
        cy.checkpoint()
        if not holdings and key not in owners:
            continue
        rows: list[tuple[dict, tuple]] = []
        ids: set[str] = set()
        ok = True
        for f in fs:
            u = _usable(f)
            if u is None or u[0] in ids:                  # unreadable, or a repeated id (ambiguous counts)
                ok = False
                break
            ids.add(u[0])
            rows.append((f, u))
        if not ok:
            book.skipped.add(key)
            continue
        _match_market(key[0], key[1], rows, book)
    return book


def bot_exit_markets(fills: Iterable[dict], env: str | None = None) -> set[str]:
    """Tickers where an owner fill closed contracts a BOT lot held. `env` keeps only fills of that env (a fill
    with no env counts as any env, as elsewhere). Unsettled-ness is the caller's filter."""
    fl = [f for f in fills or () if isinstance(f, dict) and (env is None or not f.get("env") or f.get("env") == env)]
    return {e.ticker for e in match_exits(fl).events if e.source == BOT}


def settlement_lookup(settlements: Iterable[dict]) -> dict[str, tuple[str, datetime | None]]:
    """ticker -> (result yes/no, settle time or None) from settlement docs (the last one per ticker wins)."""
    out: dict[str, tuple[str, datetime | None]] = {}
    for s in settlements or ():
        cy.checkpoint()
        if not isinstance(s, dict):
            continue
        t, r = s.get("ticker"), s.get("market_result") or s.get("result")
        if t and r in ("yes", "no"):
            out[str(t)] = (r, fq._ts(s.get("ts")) or fq._ts(s.get("settled_time")))
    return out
