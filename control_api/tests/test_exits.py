"""Early exits (services/exits.py): owner sales matched by holdings, booked at the sale on the row that held them.

Synthetic tickers and prices only. Kalshi V2 shapes: `outcome_side` is the side a fill GAINS; `action` is not a
direction (the bot buying NO is action sell). An owner selling NO held is a fill gaining YES at 1 - sale price.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest

from control_api.services import analytics as an
from control_api.services import exits
from control_api.services import ledger as ledgersvc
from control_api.services import periods as per
from control_api.services import pnl as pnlsvc
from control_api.services import returns as retsvc
from control_api.services import strategies as strat

UTC = timezone.utc
T0 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
TK = "KXTEST-26NOV26-A"
CELLS = [[0.01, 0.99, 0, 1000, "no"], [0.01, 0.99, 0, 1000, "yes"]]   # synthetic: every price and time


def fx(fid, *, ts, side, price, count=10, fee=0.0, source="bot", strategy="maker", ticker=TK, env="demo",
       action=None, outcome=True, **extra):
    """A Kalshi V2-shaped fill gaining `side` at `price` (dollars)."""
    d = {"fill_id": fid, "order_id": f"o-{fid}", "ticker": ticker, "side": side, "count": count,
         "yes_price_dollars": f"{price if side == 'yes' else 1 - price:.4f}",
         "no_price_dollars": f"{price if side == 'no' else 1 - price:.4f}", "fee_cost": f"{fee:.4f}",
         "is_taker": False, "env": env, "ts": ts, "source": source,
         "strategy": strategy if source == "bot" else None,
         "action": action or ("buy" if side == "yes" else "sell"), **extra}
    if outcome:
        d["outcome_side"] = side
    return d


def st(ticker, result, ts):
    return {"ticker": ticker, "market_result": result, "ts": ts, "settled_time": ts.isoformat()}


def worked():
    """The contract's worked example: bot buys 10 NO at 0.90 (fee 0); the owner sells them at 0.30 (a fill gaining
    10 YES at 0.70, fee 0.10)."""
    return [fx("b1", ts=T0, side="no", price=0.90),
            fx("y1", ts=T0 + timedelta(hours=1), side="yes", price=0.70, fee=0.10, source="you", action="sell")]


# ---------------------------------------------------------------- matching
def test_worked_example_books_minus_6_10_on_the_bot_row_at_the_sale():
    book = exits.match_exits(worked())
    assert len(book.events) == 1
    e = book.events[0]
    assert (e.lot_fill_id, e.closing_fill_id, e.source, e.strategy, e.side) == ("b1", "y1", "bot", "maker", "no")
    assert e.count == 10 and e.entry_price == pytest.approx(0.90) and e.exit_price == pytest.approx(0.30)
    assert e.pnl == pytest.approx(-6.10) and e.ts == T0 + timedelta(hours=1)
    assert book.sold == {"b1": 10} and book.closing == {"y1": 10}
    assert exits.bot_exit_markets(worked()) == {TK}
    assert book.exit_view("b1") == {"count": 10, "price": 0.3, "ts": T0 + timedelta(hours=1), "pnl": -6.1}
    assert book.closes_view("y1") == {"count": 10, "side": "no", "price": 0.3, "source": "bot"}
    # today the same -6.10 appears only at settlement, split between the two rows; the totals agree either way
    for result in ("yes", "no"):
        today = sum(pnlsvc.fill_pnl(f, result) for f in worked())
        assert today == pytest.approx(-6.10)
        s = (result, T0 + timedelta(days=1))
        got = [b for f in worked() for b in book.bookings(f, s)]
        assert sum(b.pnl for b in got) == pytest.approx(-6.10)
        assert [b.kind for b in got] == ["exit"]              # nothing left for settlement


def test_owner_lots_first_then_bot_lots_and_bot_offsets_make_no_event():
    fills = [fx("b1", ts=T0, side="no", price=0.85, count=5),
             fx("y1", ts=T0 + timedelta(minutes=1), side="no", price=0.88, count=3, source="you"),
             fx("y2", ts=T0 + timedelta(minutes=2), side="yes", price=0.20, count=6, source="you"),   # sells 6 NO
             fx("b2", ts=T0 + timedelta(minutes=3), side="yes", price=0.10, count=1)]                 # bot offset
    book = exits.match_exits(fills)
    assert [(e.lot_fill_id, e.count, e.source) for e in book.events] == [("y1", 3, "you"), ("b1", 3, "bot")]
    assert book.closes_view("y2")["source"] == "mixed"
    assert book.offset == {"b1": 1, "b2": 1}                  # netted by a bot fill: booked as today
    assert book.sold == {"y1": 3, "b1": 3} and book.closing == {"y2": 6}
    assert [(lot.fid, lot.remaining) for lot in book.holdings[("demo", TK)]] == [("b1", 1)]


def test_bot_offset_consumes_bot_lots_before_owner_lots():
    fills = [fx("y1", ts=T0, side="no", price=0.85, count=2, source="you"),
             fx("b1", ts=T0 + timedelta(minutes=1), side="no", price=0.86, count=2),
             fx("b2", ts=T0 + timedelta(minutes=2), side="yes", price=0.10, count=2)]
    book = exits.match_exits(fills)
    assert book.events == [] and book.offset == {"b1": 2, "b2": 2}
    assert [lot.fid for lot in book.holdings[("demo", TK)]] == ["y1"]


def test_unmatched_remainder_of_a_closing_fill_becomes_a_lot():
    fills = [fx("b1", ts=T0, side="no", price=0.90, count=4),
             fx("y1", ts=T0 + timedelta(minutes=1), side="yes", price=0.20, count=10, source="you", fee=0.05)]
    book = exits.match_exits(fills)
    assert book.closing == {"y1": 4} and book.rest(fills[1]) == 6
    lots = book.holdings[("demo", TK)]
    assert [(lot.fid, lot.side, lot.remaining, lot.source) for lot in lots] == [("y1", "yes", 6, "you")]


@pytest.mark.parametrize("bad", [
    {"outcome": False, "action": "sell"},                    # legacy shape: `side` may be the side SOLD
    {"count": "nan"}, {"count": -1}, {"fill_id": ""},
])
def test_fail_safe_market_gets_no_matching(bad):
    kw = dict(bad)
    fid = kw.pop("fill_id", "y1")
    fills = [fx("b1", ts=T0, side="no", price=0.90),
             fx(fid, ts=T0 + timedelta(hours=1), side="yes", price=0.70, fee=0.10, source="you", **kw)]
    book = exits.match_exits(fills)
    assert book.events == [] and ("demo", TK) in book.skipped
    s = ("no", T0 + timedelta(days=1))
    for f in fills:                                        # booked exactly as today
        today = pnlsvc.fill_pnl(f, "no")
        assert [b.pnl for b in book.bookings(f, s)] == ([] if today is None else [today])


def test_legacy_buy_without_outcome_side_still_matches_and_repeated_ids_do_not():
    fills = [fx("b1", ts=T0, side="no", price=0.90, outcome=False, action="buy"),
             fx("y1", ts=T0 + timedelta(hours=1), side="yes", price=0.70, source="you")]
    assert len(exits.match_exits(fills).events) == 1
    dup = fills + [dict(fills[1])]
    assert exits.match_exits(dup).events == []


def test_markets_and_envs_are_matched_separately():
    fills = worked() + [fx("b9", ts=T0, side="no", price=0.9, ticker="KXTEST-26NOV26-B"),
                        fx("y9", ts=T0 + timedelta(hours=1), side="yes", price=0.7, source="you", env="live",
                           ticker="KXTEST-26NOV26-B")]
    book = exits.match_exits(fills)
    assert [e.ticker for e in book.events] == [TK]
    assert exits.bot_exit_markets(fills, env="live") == set()
    assert exits.bot_exit_markets(fills, env="demo") == {TK}


def test_owner_closing_owner_lots_is_not_a_bot_exit_market():
    fills = [fx("y0", ts=T0, side="no", price=0.9, source="you"),
             fx("y1", ts=T0 + timedelta(hours=1), side="yes", price=0.7, source="you")]
    assert len(exits.match_exits(fills).events) == 1 and exits.bot_exit_markets(fills) == set()


# ---------------------------------------------------------------- the invariant (randomised)
def _random_market(rng: random.Random, ticker: str, n: int) -> list[dict]:
    out = []
    for i in range(n):
        side = rng.choice(("yes", "no"))
        src = rng.choice(("bot", "bot", "you"))
        count = rng.choice((1, 2, 3, 5, 10, 0.5, 2.25, 7))
        out.append(fx(f"{ticker}-{i}", ts=T0 + timedelta(minutes=rng.randint(0, 600)), side=side,
                      price=rng.randint(1, 99) / 100, count=count, fee=rng.choice((0.0, 0.01, 0.07, 0.13)),
                      source=src, strategy=rng.choice(("maker", "arb")), ticker=ticker))
    return out


def test_randomised_invariant_totals_never_change_only_timing_and_owner():
    rng = random.Random(20261128)
    for trial in range(400):
        fills = []
        for m in range(rng.randint(1, 4)):
            fills += _random_market(rng, f"KXTEST-26NOV2{m}-R{trial}", rng.randint(1, 12))
        rng.shuffle(fills)
        book = exits.match_exits(fills)
        by_t: dict[str, list[dict]] = {}
        for f in fills:
            by_t.setdefault(f["ticker"], []).append(f)
        for t, fs in by_t.items():
            ev_pnl = sum(e.pnl for e in book.events if e.ticker == t)
            for result in ("yes", "no"):
                s = (result, T0 + timedelta(days=2))
                today = sum(pnlsvc.fill_pnl(f, result) for f in fs)
                new = sum(b.pnl for f in fs for b in book.bookings(f, s))
                assert new == pytest.approx(today, abs=1e-9), (trial, t, result)
                rest = sum(b.pnl for f in fs for b in book.bookings(f, s) if b.kind == "settle")
                assert ev_pnl + rest == pytest.approx(today, abs=1e-9)
            # unsettled: only the exits are booked, and they equal the events
            assert sum(b.pnl for f in fs for b in book.bookings(f, None)) == pytest.approx(ev_pnl, abs=1e-9)
        # matched counts never exceed a fill's contracts
        for f in fills:
            assert book.matched(f["fill_id"]) <= pnlsvc.fill_count(f) + 1e-9


# ---------------------------------------------------------------- trade rows: money vs research
def _rows(fills, settlements):
    return an.trade_rows(fills, settlements, [], cells=CELLS, series_list=["KXTEST"], env="demo")


def _by(rows):
    return {r["fill_id"]: an.public_trade(r) for r in rows}


def test_trade_rows_before_settlement_closed_rows():
    rows = _rows(worked(), [])
    t = _by(rows)
    assert t["b1"]["status"] == "closed" and t["b1"]["result"] is None and t["b1"]["pnl"] == -6.1
    assert t["b1"]["settled_utc"] == an.iso(T0 + timedelta(hours=1))
    assert t["b1"]["exit"] == {"count": 10, "price": 0.3, "ts": an.iso(T0 + timedelta(hours=1)), "pnl": -6.1}
    assert t["b1"]["closes"] is None
    assert t["y1"]["status"] == "closed" and t["y1"]["pnl"] is None and t["y1"]["result"] is None
    assert t["y1"]["closes"] == {"count": 10, "side": "no", "price": 0.3, "source": "bot"} and t["y1"]["exit"] is None
    # research fields underneath are unchanged: still open, held to settlement
    raw = {r["fill_id"]: r for r in rows}
    assert raw["b1"]["status"] == "open" and raw["b1"]["_settled"] is None
    assert an.public_trade(raw["b1"], research=True)["status"] == "open"
    assert [r["fill_id"] for r in an.filter_trades(rows, since=T0 - timedelta(days=1), status="closed")] == \
        ["y1", "b1"]


def test_trade_rows_after_settlement_sold_row_is_settled_with_its_held_result():
    s = [st(TK, "no", T0 + timedelta(days=1))]
    t = _by(_rows(worked(), s))
    assert t["b1"]["status"] == "settled" and t["b1"]["result"] == "win" and t["b1"]["pnl"] == -6.1
    assert t["y1"]["status"] == "closed" and t["y1"]["pnl"] is None and t["y1"]["result"] is None
    csv = {r["fill_id"]: an.public_trade(r, research=True) for r in _rows(worked(), s)}
    assert csv["b1"]["pnl"] == pytest.approx(10 * (1 - 0.9), abs=0.01)     # research export: held to settlement
    assert csv["y1"]["pnl"] == pytest.approx(-0.7 * 10 - 0.10, abs=0.01)


def test_partly_sold_open_row_stays_open_with_its_exit():
    fills = [fx("b1", ts=T0, side="no", price=0.90, count=10),
             fx("y1", ts=T0 + timedelta(hours=1), side="yes", price=0.70, count=4, source="you")]
    t = _by(_rows(fills, []))
    assert t["b1"]["status"] == "open" and t["b1"]["pnl"] is None and t["b1"]["exit"]["count"] == 4
    t = _by(_rows(fills, [st(TK, "yes", T0 + timedelta(days=1))]))
    # 4 sold at 0.30 (-2.40), 6 held and lost (-5.40)
    assert t["b1"]["status"] == "settled" and t["b1"]["result"] == "loss" and t["b1"]["pnl"] == -7.8


def _research(summary):
    keys = ("by_cell", "by_series", "by_band", "by_ttc", "calibration", "win_rate_by_strategy", "fill_quality")
    out = {k: summary[k] for k in keys}
    out["totals"] = {k: summary["totals"][k] for k in ("settled_fills", "contracts", "win_rate")}
    return out


def test_research_views_do_not_move_and_money_moves_only_in_timing_and_owner():
    s = [st(TK, "no", T0 + timedelta(days=1))]
    now = T0 + timedelta(days=2)
    legacy = [dict(f) for f in worked()]
    legacy[1].pop("outcome_side")                                        # the fail-safe shape: no matching
    with_exit = an.summary(_rows(worked(), s), [], [], days=30, env="demo", now=now, cells=CELLS, expectations={})
    today = an.summary(_rows(legacy, s), [], [], days=30, env="demo", now=now, cells=CELLS, expectations={})
    assert _research(with_exit) == _research(today)
    assert today["totals"]["pnl"] == pytest.approx(1.0)                   # held: the bot NO won
    assert with_exit["totals"]["pnl"] == pytest.approx(-6.10)             # the owner's sale lands on the bot row
    mt_e = an.my_trades(_rows(worked(), s), days=30, env="demo", now=now)
    mt_t = an.my_trades(_rows(legacy, s), days=30, env="demo", now=now)
    assert mt_e["totals"]["pnl"] + mt_e["bot"]["pnl"] == pytest.approx(mt_t["totals"]["pnl"] + mt_t["bot"]["pnl"])
    assert mt_e["totals"]["win_rate"] == mt_t["totals"]["win_rate"]
    # before settlement the exit is already booked, on the sale's day
    early = an.summary(_rows(worked(), []), [], [], days=30, env="demo", now=now, cells=CELLS, expectations={})
    assert early["totals"]["pnl"] == pytest.approx(-6.10) and early["totals"]["settled_fills"] == 0
    assert early["totals"]["max_drawdown"] == pytest.approx(-6.10)
    assert [p["date"] for p in early["pnl_curve"] if p["pnl"]] == [T0.date().isoformat()]
    assert early["totals"]["open_fills"] == 0


def test_pnl_windows_book_the_exit_at_the_sale():
    now = T0 + timedelta(days=3)
    fills = worked()
    s = [st(TK, "no", T0 + timedelta(days=1))]
    w = pnlsvc.windows(fills, s, now)
    assert w == {"d7": -6.1, "d30": -6.1, "settled_fills": 1}
    since = T0 + timedelta(hours=2)                                        # after the sale, before settlement
    r = pnlsvc.realised_by_source(fills, s, since=since)
    assert r["maker"] is None and r["you"] is None and r["total"] is None   # nothing left to settle
    r = pnlsvc.realised_by_source(fills, s, since=T0)
    assert r["maker"] == -6.1 and r["you"] is None and r["total"] == -6.1
    f = pnlsvc.realised_for_fills(fills, s)
    assert f["maker"] == -6.1 and f["total"] == -6.1
    wf = pnlsvc.windows_by_fill(fills, [], lo7=now - timedelta(days=7), lo30=now - timedelta(days=30), hi=now)
    assert wf == {"d7": -6.1, "d30": -6.1, "settled_fills": 1}            # booked though still unsettled


def test_ticker_labels_count_net_holdings_by_outcome_side():
    fills = [fx("b1", ts=T0, side="no", price=0.90, count=10),                    # action sell: a BUY of NO
             fx("y1", ts=T0 + timedelta(hours=1), side="yes", price=0.70, count=4, source="you", action="sell")]
    lab = strat.ticker_labels(fills)[TK]
    assert lab["count"] == {("bot", "maker", "no"): 6}
    assert lab["sources"] == {"bot", "you"}
    legacy = [fx("b1", ts=T0, side="no", price=0.9, count=10, outcome=False, action="sell")]
    assert strat.ticker_labels(legacy)[TK]["count"] == {("bot", "maker", "no"): -10}   # old rule kept (fail safe)


def test_returns_and_ledger_book_the_exit_on_its_own_day():
    s = [st(TK, "no", T0 + timedelta(days=2))]
    now = T0 + timedelta(days=3)
    rows = _rows(worked(), s)
    body = retsvc.build(rows, [], [], zone=UTC, tzname="UTC", granularity="day", days=7, env="demo",
                        env_is_current=False, now=now)
    by_day = {p["start_local"]: p for p in body["periods"]}
    assert by_day[T0.date().isoformat()]["realized_pnl"] == -6.1
    assert by_day[T0.date().isoformat()]["settled_fills"] == 1
    assert by_day[(T0 + timedelta(days=2)).date().isoformat()]["realized_pnl"] == 0
    assert body["totals"]["realized_pnl"] == -6.1
    hits = retsvc.period_fills(rows, zone=UTC, start=T0.date(), end=T0.date(), now=now)
    assert [(h["fill_id"], h["pnl"]) for h in hits] == [("b1", -6.1)]
    led = ledgersvc.build(rows, [], zone=UTC, tzname="UTC", since=T0 - timedelta(days=1), until=None,
                          snapshots=[], flows=[], now=now, all_rows=rows)
    sb = {r["strategy"]: r for r in led["settled_by_strategy"]}
    assert sb["maker"]["realized_pnl"] == -6.1 and sb["maker"]["settled_fills"] == 1
    assert sb["maker"]["wins"] == 0 and sb["maker"]["exits"] == 1
    assert "you" not in sb and sb["total"]["realized_pnl"] == -6.1
    # fill-date ledger totals stay held-to-settlement
    tot = {r["strategy"]: r for r in led["strategies"]}
    assert tot["maker"]["realized_pnl"] == pytest.approx(1.0)
    before = _rows(worked(), [])
    led = ledgersvc.build(before, [], zone=UTC, tzname="UTC", since=T0 - timedelta(days=1), until=None,
                          snapshots=[], flows=[], now=now, all_rows=before)
    tot = {r["strategy"]: r for r in led["strategies"]}
    assert tot["maker"]["open_cost"] == 0 and tot["maker"]["open_fills"] == 0


def test_period_summary_uses_money_and_keeps_win_counts():
    period = {"id": "p1", "name": "P1", "started_at": T0 - timedelta(days=1), "ended_at": None,
              "current": True}
    now = T0 + timedelta(days=3)
    out = per.summarize(worked(), [], period, env="demo", source="bot", now=now)
    assert out["pnl"] == -6.1 and out["settled"] == 0 and out["open_fills"] == 0
    out = per.summarize(worked(), [st(TK, "no", T0 + timedelta(days=1))], period, env="demo", source="bot", now=now)
    assert out["pnl"] == -6.1 and out["settled"] == 1 and out["wins"] == 1
    assert out["total"]["pnl"] == -6.1                                     # bot -6.10, the owner's row 0


def test_no_exit_means_every_money_view_is_exactly_today():
    rng = random.Random(7)
    fills = [f for f in _random_market(rng, "KXTEST-26NOV27-Z", 30) if f["source"] == "bot"]
    s = [st("KXTEST-26NOV27-Z", "yes", T0 + timedelta(days=1))]
    rows = _rows(fills, s)
    for r in rows:
        assert r["_pub"] is None and r["exit"] is None and r["closes"] is None
        assert [b.pnl for b in r["_book"]] == ([r["_pnl"]] if r["_settled"] else [])


# ---------------------------------------------------------------- API (MemoryStore, no network)
from control_api.tests.test_analytics import env  # noqa: E402,F401  (synthetic-cells env)


def _api_fills():
    now = datetime.now(UTC)
    a, b = now - timedelta(hours=3), now - timedelta(hours=2)
    fills = [fx("b1", ts=a, side="no", price=0.90), fx("y1", ts=b, side="yes", price=0.70, fee=0.10, source="you",
                                                       action="sell")]
    for f in fills:
        f["created_time"] = f["ts"].isoformat()
    return fills, b


@pytest.mark.asyncio
async def test_api_trades_my_trades_and_activity_show_the_exit(env):
    fills, b = _api_fills()
    await env.store.upsert_fills(fills)
    r = await env.client.get("/api/analytics/trades?source=all&days=7", headers=env.auth)
    assert r.status_code == 200, r.text
    t = {x["fill_id"]: x for x in r.json()["trades"]}
    assert t["b1"]["status"] == "closed" and t["b1"]["pnl"] == -6.1 and t["b1"]["exit"]["price"] == 0.3
    assert t["y1"]["closes"] == {"count": 10, "side": "no", "price": 0.3, "source": "bot"}
    r = await env.client.get("/api/analytics/trades?source=all&days=7&status=closed", headers=env.auth)
    assert {x["fill_id"] for x in r.json()["trades"]} == {"b1", "y1"}
    csv = (await env.client.get("/api/analytics/trades.csv?source=all&days=7", headers=env.auth)).text
    assert "closed" not in csv                                      # research export: held to settlement
    mt = (await env.client.get("/api/analytics/my-trades?days=7", headers=env.auth)).json()
    assert mt["bot"]["pnl"] == -6.1 and mt["totals"]["pnl"] == 0 and mt["totals"]["open_fills"] == 0
    s = (await env.client.get("/api/analytics/summary?days=7", headers=env.auth)).json()
    assert s["totals"]["pnl"] == -6.1 and s["totals"]["settled_fills"] == 0
    act = (await env.client.get("/api/activity?limit=50", headers=env.auth)).json()
    rows = {x["fill_id"]: x for x in act["fills"]}
    assert rows["y1"]["action"] == "sell" and rows["y1"]["closes"]["source"] == "bot"
    assert rows["b1"]["action"] == "buy" and rows["b1"]["closes"] is None   # Kalshi said "sell": a buy of NO


@pytest.mark.asyncio
async def test_api_activity_without_owner_fills_reads_nothing_extra(env, monkeypatch):
    fills, _ = _api_fills()
    await env.store.upsert_fills(fills[:1])
    calls = []
    real = env.store.list_fills

    async def counting(**kw):
        calls.append(kw)
        return await real(**kw)
    monkeypatch.setattr(env.store, "list_fills", counting)
    act = (await env.client.get("/api/activity?limit=50", headers=env.auth)).json()
    assert act["fills"][0]["action"] == "buy" and act["fills"][0]["closes"] is None
    assert not any(c.get("limit") == 20000 and c.get("fields") and "action" in c["fields"] for c in calls)


# ---------------------------------------------------------------- nothing settled: an exit still books (Today, since)
class _Counting:
    """Wraps the store's list_fills: records each call's fields; `fail_full` makes full (non-probe) reads raise."""

    def __init__(self, store, monkeypatch, fail_full=False):
        self.calls = []
        real = store.list_fills

        async def wrapped(**kw):
            probe = tuple(kw.get("fields") or ()) == pnlsvc.PROBE_FIELDS
            self.calls.append("probe" if probe else "full")
            if fail_full and not probe:
                raise RuntimeError("store down")
            return await real(**kw)
        monkeypatch.setattr(store, "list_fills", wrapped)


@pytest.mark.asyncio
async def test_today_and_since_show_an_exit_with_no_settlement(env):
    fills, sale = _api_fills()
    await env.store.upsert_fills(fills)
    since = sale - timedelta(minutes=30)
    res, settl, got = await pnlsvc.by_source_since(env.store, since, env="demo")
    assert settl == [] and res["maker"] == -6.1 and res["you"] is None and res["total"] == -6.1
    st_ = (await env.client.get("/api/status", headers=env.auth)).json()
    assert st_["pnl_today"]["maker"] == -6.1 and st_["pnl_today"]["bot"] == -6.1
    r = await env.client.get(f"/api/since?ts={since.isoformat().replace('+00:00', 'Z')}", headers=env.auth)
    assert r.status_code == 200, r.text
    assert r.json()["pnl_change"] == -6.1 and r.json()["settled"] == 0
    fills_, settl_ = await pnlsvc.pair_rows(env.store, datetime.now(UTC))
    assert settl_ == [] and fills_
    maker, arb = pnlsvc.pair_from_rows(fills_, settl_, datetime.now(UTC), env="demo")
    assert maker["d30"] == -6.1 and arb is None


@pytest.mark.asyncio
async def test_no_settlement_and_no_owner_fill_does_only_the_probe(env, monkeypatch):
    fills, sale = _api_fills()
    await env.store.upsert_fills(fills[:1])
    c = _Counting(env.store, monkeypatch)
    res, _, got = await pnlsvc.by_source_since(env.store, sale - timedelta(hours=2), env="demo")
    assert res["total"] is None and got == [] and c.calls == ["probe"]
    assert await pnlsvc.pair_rows(env.store, datetime.now(UTC)) == ([], [])
    assert c.calls == ["probe", "probe"]


@pytest.mark.asyncio
async def test_no_settlement_owner_in_other_env_or_failed_read_fails_soft(env, monkeypatch):
    fills, sale = _api_fills()
    await env.store.upsert_fills(fills)
    res, _, _ = await pnlsvc.by_source_since(env.store, sale - timedelta(minutes=30), env="live")
    assert res["total"] is None                                     # the owner fill is demo: nothing in live
    c = _Counting(env.store, monkeypatch, fail_full=True)
    res, settl, got = await pnlsvc.by_source_since(env.store, sale - timedelta(minutes=30), env="demo")
    assert res["total"] is None and got == [] and c.calls == ["probe", "full"]    # today's figures, no raise


# ---------------------------------------------------------------- security review follow-ups (EE-1, EE-2, EE-3)
def test_ee1_settled_alert_reports_only_the_newly_settled_markets(env, monkeypatch):
    other = "KXTEST-26NOV26-B"
    fills = worked() + [fx("b2", ts=T0, side="yes", price=0.90, count=1, ticker=other)]   # A: exit -6.10, unsettled
    sent = []
    monkeypatch.setattr(env.runner, "alert_settings", lambda: {"mode": "every_fill"})
    monkeypatch.setattr(env.runner, "_notify", lambda kind, title, body: sent.append(body))
    env.runner._alert_settled([st(other, "yes", T0 + timedelta(days=1))], fills)
    assert len(sent) == 1 and "0.10" in sent[0]                   # B's own settlement only
    assert "6.10" not in sent[0] and "6.00" not in sent[0]        # A's early exit never leaks in


def test_ee2_drilldown_rows_add_up_to_each_bar():
    fills = [fx("b1", ts=T0, side="no", price=0.90, count=10),
             fx("y1", ts=T0 + timedelta(hours=1), side="yes", price=0.70, count=4, source="you")]
    day2 = T0 + timedelta(days=1)
    now = T0 + timedelta(days=3)
    for s, expect in (([], {T0.date(): -2.4}), ([st(TK, "no", day2)], {T0.date(): -2.4, day2.date(): 0.6})):
        rows = _rows(fills, s)
        body = retsvc.build(rows, [], [], zone=UTC, tzname="UTC", granularity="day", days=7, env="demo",
                            env_is_current=False, now=now)
        bars = {p["start_local"]: p["realized_pnl"] for p in body["periods"]}
        for d, v in expect.items():
            hits = retsvc.period_fills(rows, zone=UTC, start=d, end=d, now=now)
            assert [h["fill_id"] for h in hits] == ["b1"] and hits[0]["pnl"] == v == bars[d.isoformat()]


@pytest.mark.asyncio
async def test_ee3_uncertain_block_alerts_once_until_a_clean_computation(env, monkeypatch):
    import asyncio
    sent = []

    async def fake(title, body, *, priority, key):
        sent.append((title, key))
    monkeypatch.setattr(env.runner, "_send_throttled", fake)
    env.runner._exit_block_uncertain("demo")
    env.runner._exit_block_uncertain("demo")
    await asyncio.sleep(0.01)
    assert [t for t, _ in sent] == ["Rebuy block may be incomplete"]
    env.runner._exit_block_uncertain("live")
    env.runner._exit_block_clean.add("demo")
    env.runner._exit_block_warned.clear()
    env.runner._exit_block_uncertain("demo")                 # a clean computation exists: never again
    await asyncio.sleep(0.01)
    assert [k for _, k in sent] == ["exit-block-uncertain@demo", "exit-block-uncertain@live"]


@pytest.mark.asyncio
async def test_ee3_failed_stored_fills_read_on_first_refresh_alerts(env, monkeypatch):
    import asyncio
    sent = []

    async def fake(title, body, *, priority, key):
        sent.append(title)

    async def boom(**kw):
        raise RuntimeError("store down")
    monkeypatch.setattr(env.runner, "_send_throttled", fake)
    monkeypatch.setattr(env.store, "list_fills", boom)
    out = await env.runner.refresh_exit_block("demo")
    await asyncio.sleep(0.01)
    assert out == frozenset() and sent == ["Rebuy block may be incomplete"]
