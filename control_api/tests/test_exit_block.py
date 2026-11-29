"""Owner-exit rebuy block (docs/API.md "Early exits", rebuy block): markets where an owner fill closed contracts a BOT
lot held, not yet settled, get no new maker bid (strategy hook set around main()) and no arbitrage set; GET
/api/status lists them as `exit_blocked`. Synthetic tickers and prices only.

Fail safe: every read is bounded and soft (the last known set is kept), the block never stops the pass, an inactive
hook is alerted once, and Stop never waits on any of it."""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from control_api import runner as runmod
from control_api.db import MemoryStore
from control_api.runner import Runner
from control_api.services import botfiles

pytestmark = pytest.mark.asyncio

UTC = timezone.utc
TK = "KXTEST-26NOV26-A"
TK2 = "KXTEST-26NOV26-B"


class Alerter:
    def __init__(self):
        self.sent = []

    async def send(self, title, body="", priority="default", **kw):
        self.sent.append((title, body))
        return True

    def titles(self, t):
        return [x for x in self.sent if x[0] == t]


def fx(fid, *, side, price, hours_ago, source="bot", ticker=TK, env="demo", count=10):
    """A Kalshi V2-shaped stored fill gaining `side` at `price`."""
    return {"fill_id": fid, "order_id": f"o-{fid}", "ticker": ticker, "side": side, "outcome_side": side,
            "count": count, "yes_price_dollars": f"{price if side == 'yes' else 1 - price:.4f}",
            "no_price_dollars": f"{price if side == 'no' else 1 - price:.4f}", "fee_cost": "0.0000",
            "is_taker": False, "env": env, "ts": datetime.now(UTC) - timedelta(hours=hours_ago), "source": source,
            "strategy": "maker" if source == "bot" else None, "action": "buy" if side == "yes" else "sell"}


def owner_sale(ticker=TK, env="demo", tag=""):
    """The bot buys 10 NO at 0.90; the owner sells them (a fill gaining 10 YES at 0.70)."""
    return [fx(f"b{tag}{ticker}{env}", side="no", price=0.90, hours_ago=3, ticker=ticker, env=env),
            fx(f"y{tag}{ticker}{env}", side="yes", price=0.70, hours_ago=1, source="you", ticker=ticker, env=env)]


@pytest.fixture
def demo_keys(monkeypatch):
    monkeypatch.setenv("KALSHI_DEMO_API_KEY_ID", "kid")
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY", "pk")


class Hooks:
    def __init__(self):
        self.local = threading.local()
        self.calls = []

    def set(self, tickers):
        self.calls.append(("set", sorted(tickers)))
        self.local.t = frozenset(tickers)

    def clear(self):
        self.calls.append(("clear",))
        self.local.t = frozenset()

    def seen(self):
        return getattr(self.local, "t", frozenset())


@pytest.fixture
def strat(monkeypatch, bot_paths):
    """The installed strategy with recording block hooks and a main() that records what it saw."""
    ms = botfiles.strategy()
    h = Hooks()
    monkeypatch.setattr(ms, "set_blocked_markets", h.set, raising=False)
    monkeypatch.setattr(ms, "clear_blocked_markets", h.clear, raising=False)
    h.mains = []
    monkeypatch.setattr(ms, "main", lambda: h.mains.append(h.seen()) or 0)
    return SimpleNamespace(ms=ms, h=h)


class Kalshi:
    def __init__(self):
        self.cancelled = []
        self.orders = [{"order_id": "a", "client_order_id": "mm-1", "ticker": TK},
                       {"order_id": "b", "client_order_id": "mm-2", "ticker": TK2},
                       {"order_id": "c", "client_order_id": "manual-1", "ticker": TK},
                       {"order_id": "d", "client_order_id": "arb-1", "ticker": TK}]

    def get_orders(self, status=None):
        return list(self.orders)

    def cancel_order(self, order_id, market_ticker=None):
        self.cancelled.append(order_id)


async def _runner(settings, kalshi=None, store=None) -> Runner:
    store = store or MemoryStore()
    await store.set_state(by="owner", desired="running")
    k = kalshi or Kalshi()
    r = Runner(settings, store, kalshi_factory=lambda m: k)
    r.alerter = Alerter()
    r.last_monitor_utc = datetime.now(UTC)
    await r.rehydrate()
    r.alerter.sent.clear()
    return r


async def _seed(r, fills=(), settlements=()):
    """Write fills/settlements the way a fills sync does (which also bumps the P&L generation)."""
    if fills:
        await r.store.upsert_fills([dict(f) for f in fills])
    if settlements:
        await r.store.upsert_settlements([dict(s) for s in settlements])
    r._pnl_gen += 1


async def _pass(r):
    r.last_pass_started_utc = None
    await r._pass("t")
    await asyncio.sleep(0)                           # spawned alerts


# ---------------------------------------------------------------- the normal path
async def test_no_owner_sale_never_calls_the_hook_and_status_is_empty(settings, demo_keys, strat):
    r = await _runner(settings)
    await _seed(r, [fx("b1", side="no", price=0.9, hours_ago=2)])
    await _pass(r)
    assert strat.h.mains == [frozenset()] and ("set", []) not in strat.h.calls
    assert all(c == ("clear",) for c in strat.h.calls)
    assert r.last_error is None and r.status()["exit_blocked"] == []
    assert not r.alerter.titles("Not rebuying a market you sold")


async def test_owner_sale_blocks_the_market_and_notifies_once(settings, demo_keys, strat):
    r = await _runner(settings)
    await _seed(r, owner_sale() + [fx("b9", side="no", price=0.9, hours_ago=2, ticker=TK2)])
    await _pass(r)
    assert strat.h.mains == [frozenset({TK})]                  # applied in the order-step thread, then cleared
    assert strat.h.calls == [("set", [TK]), ("clear",)]
    assert r.status()["exit_blocked"] == [TK] and r.last_error is None
    assert len(r.alerter.titles("Not rebuying a market you sold")) == 1
    assert TK in r.alerter.titles("Not rebuying a market you sold")[0][1]
    await _seed(r)
    await _pass(r)
    assert strat.h.mains[-1] == frozenset({TK})
    assert len(r.alerter.titles("Not rebuying a market you sold")) == 1   # first time only
    assert not r.alerter.titles("Rebuy block not active")


async def test_owner_closing_own_lot_or_bot_offset_does_not_block(settings, demo_keys, strat):
    r = await _runner(settings)
    await _seed(r, [fx("y1", side="no", price=0.9, hours_ago=3, source="you"),
                    fx("y2", side="yes", price=0.7, hours_ago=2, source="you"),           # owner closes own lot
                    fx("b1", side="no", price=0.9, hours_ago=3, ticker=TK2),
                    fx("b2", side="yes", price=0.7, hours_ago=2, ticker=TK2)])             # bot offsets itself
    await _pass(r)
    assert r.status()["exit_blocked"] == [] and strat.h.mains == [frozenset()]


async def test_settlement_unblocks(settings, demo_keys, strat):
    r = await _runner(settings)
    await _seed(r, owner_sale())
    await _pass(r)
    assert r.status()["exit_blocked"] == [TK]
    await _seed(r, settlements=[{"ticker": TK, "market_result": "no", "ts": datetime.now(UTC)}])
    await _pass(r)
    assert r.status()["exit_blocked"] == [] and strat.h.mains[-1] == frozenset()


async def test_demo_and_live_are_separate(settings, demo_keys, strat):
    r = await _runner(settings)
    await _seed(r, owner_sale(env="live") + owner_sale(ticker=TK2, env="demo"))
    await _pass(r)
    assert r.status()["exit_blocked"] == [TK2]                 # current mode demo: the live sale is not listed
    assert strat.h.mains == [frozenset({TK2})]
    assert r.exit_blocked("live") == []                        # live was never refreshed (no live pass)
    await r.refresh_exit_block("live")
    assert r.exit_blocked("live") == [TK] and r.exit_blocked("demo") == [TK2]


async def test_a_fill_without_env_counts_as_demo_only(settings, demo_keys, strat):
    r = await _runner(settings)
    fills = owner_sale()
    for f in fills:
        f.pop("env")
    await _seed(r, fills)
    assert await r.refresh_exit_block("live") == frozenset()
    assert await r.refresh_exit_block("demo") == frozenset({TK})


async def test_restart_rebuilds_the_set_from_stored_fills(settings, demo_keys, strat):
    r = await _runner(settings)
    await _seed(r, owner_sale())
    await _pass(r)
    store = r.store
    await r.lease.release(handover=None)
    r2 = await _runner(settings, store=store)                  # a new process: nothing in memory
    assert r2.status()["exit_blocked"] == []
    await _pass(r2)
    assert r2.status()["exit_blocked"] == [TK] and strat.h.mains[-1] == frozenset({TK})


async def test_standby_does_not_refresh(settings, demo_keys, strat, monkeypatch):
    r = await _runner(settings)
    called = []

    async def spy(*a, **k):
        called.append(1)
        return frozenset()
    monkeypatch.setattr(r, "refresh_exit_block", spy)
    r._leader_ready = False
    await _pass(r)
    assert called == [] and strat.h.mains == []                # fence blocked: no reads, no orders


async def test_api_status_field(env, strat):
    await env.store.upsert_fills(owner_sale())
    env.runner._pnl_gen += 1
    await env.runner.refresh_exit_block("demo")
    res = await env.client.get("/api/status", headers=env.auth)
    assert res.status_code == 200 and res.json()["exit_blocked"] == [TK]


# ---------------------------------------------------------------- fail safe
async def test_store_read_failure_keeps_the_last_known_set_and_trades(settings, demo_keys, strat, monkeypatch, caplog):
    r = await _runner(settings)
    await _seed(r, owner_sale())
    await _pass(r)
    assert r.status()["exit_blocked"] == [TK]

    async def boom(*a, **k):
        raise RuntimeError("atlas down")
    monkeypatch.setattr(r.store, "list_fills", boom)
    monkeypatch.setattr(r.store, "list_settlements", boom)
    await _seed(r)
    caplog.clear()
    await _pass(r)
    assert strat.h.mains[-1] == frozenset({TK}) and r.status()["exit_blocked"] == [TK]
    assert r.exit_block_state["demo"]["error"]
    assert any("last known set" in m for m in caplog.messages)
    assert "atlas" not in " ".join(caplog.messages)             # type names only


async def test_truncated_read_keeps_known_blocks(settings, demo_keys, strat, monkeypatch):
    r = await _runner(settings)
    await _seed(r, owner_sale())
    await r.refresh_exit_block("demo")
    monkeypatch.setattr(runmod, "EXIT_BLOCK_FILLS_MAX", 2)
    await _seed(r, [fx("n1", side="no", price=0.9, hours_ago=0.1, ticker=TK2),
                    fx("n2", side="no", price=0.9, hours_ago=0.1, ticker=TK2)])
    assert await r.refresh_exit_block("demo") == frozenset({TK})   # the 2 newest rows lack the sale: kept anyway
    assert "truncated" in r.exit_block_state["demo"]["error"]


async def test_only_a_settlement_unblocks_not_fills_ageing_out(settings, demo_keys, strat):
    r = await _runner(settings)
    r._exit_blocked["demo"] = frozenset({TK2})                  # known from before, no longer in any stored fill
    await _seed(r, owner_sale())
    assert await r.refresh_exit_block("demo") == frozenset({TK, TK2})   # wave 3: union; only a settlement unblocks


async def test_hanging_read_is_bounded_and_the_pass_still_runs(settings, demo_keys, strat, monkeypatch):
    monkeypatch.setattr(runmod, "EXIT_BLOCK_BUDGET_S", 0.2)
    r = await _runner(settings)
    r._exit_blocked["demo"] = frozenset({TK})
    gate = asyncio.Event()

    async def hang(*a, **k):
        await gate.wait()
        return []
    monkeypatch.setattr(r.store, "list_fills", hang)
    await _seed(r)
    t0 = time.monotonic()
    await _pass(r)
    gate.set()
    assert time.monotonic() - t0 < 3
    assert strat.h.mains == [frozenset({TK})] and r.last_error is None
    assert r.exit_block_state["demo"]["error"] == "TimeoutError"


async def test_compute_error_keeps_known_and_never_stops_the_pass(settings, demo_keys, strat, monkeypatch):
    r = await _runner(settings)
    r._exit_blocked["demo"] = frozenset({TK})

    def boom(*a, **k):
        raise ValueError("bad")
    monkeypatch.setattr(runmod, "exit_block_compute", boom)
    await _seed(r)
    await _pass(r)
    assert strat.h.mains == [frozenset({TK})] and r.last_error is None


async def test_slow_fresh_sync_is_not_waited_for(settings, demo_keys, strat, monkeypatch):
    monkeypatch.setattr(runmod, "EXIT_BLOCK_SYNC_WAIT_S", 0.05)
    r = await _runner(settings)
    r.fills_on_demand = True
    gate = asyncio.Event()
    calls = []

    async def slow_sync(mode, *, force=False, trigger="pass"):
        calls.append((mode, force, trigger))
        await gate.wait()
        return {"synced": True}
    monkeypatch.setattr(r, "sync_fills", slow_sync)
    await _seed(r, owner_sale())
    t0 = time.monotonic()
    got = await r.refresh_exit_block("demo")
    assert time.monotonic() - t0 < 2
    assert calls == [("demo", True, "exit_block:pass")]
    assert got == frozenset({TK}) and "fresh read slow" in r.exit_block_state["demo"]["error"]
    gate.set()
    await asyncio.sleep(0)


async def test_fresh_sync_runs_before_the_stored_read(settings, demo_keys, strat, monkeypatch):
    r = await _runner(settings)
    r.fills_on_demand = True

    async def sync(mode, *, force=False, trigger="pass"):
        await r.store.upsert_fills(owner_sale())               # the sale arrives with this very sync
        r._pnl_gen += 1
        return {"synced": True}
    monkeypatch.setattr(r, "sync_fills", sync)
    await _pass(r)
    assert strat.h.mains == [frozenset({TK})] and r.exit_block_state["demo"]["error"] is None


async def test_refresh_already_running_is_not_waited_for(settings, demo_keys, strat):
    r = await _runner(settings)
    r._exit_blocked["demo"] = frozenset({TK})
    r._exit_block_loaded.add("demo")                           # the stored set is already loaded
    async with r._exit_block_lock:
        t0 = time.monotonic()
        assert await r.refresh_exit_block("demo") == frozenset({TK})
        assert time.monotonic() - t0 < 0.5


# ---------------------------------------------------------------- the strategy hook
async def test_strategy_without_the_hook_runs_and_alerts_once(settings, demo_keys, bot_paths, monkeypatch):
    ms = botfiles.strategy()
    for name in ("set_blocked_markets", "clear_blocked_markets"):
        monkeypatch.delattr(ms, name, raising=False)
    ran = []
    monkeypatch.setattr(ms, "main", lambda: ran.append(1) or 0)
    r = await _runner(settings)
    await _seed(r, owner_sale())
    await _pass(r)
    await _pass(r)
    assert ran == [1, 1] and r.last_error is None
    alerts = r.alerter.titles("Rebuy block not active")
    assert len(alerts) == 1 and "no rebuy-block hook" in alerts[0][1]


async def test_hook_failure_never_stops_the_pass(settings, demo_keys, strat, monkeypatch):
    def bad(tickers):
        raise RuntimeError("hook broke")
    monkeypatch.setattr(strat.ms, "set_blocked_markets", bad)
    r = await _runner(settings)
    await _seed(r, owner_sale())
    await _pass(r)
    assert strat.h.mains == [frozenset()] and r.last_error is None
    assert len(r.alerter.titles("Rebuy block not active")) == 1
    assert ("clear",) in strat.h.calls                         # cleared all the same


async def test_failed_pass_cancels_bot_bids_on_blocked_markets_only(settings, demo_keys, strat, monkeypatch):
    k = Kalshi()
    r = await _runner(settings, kalshi=k)
    await _seed(r, owner_sale())

    def fail():
        raise RuntimeError("deadline stopped the pass")
    monkeypatch.setattr(strat.ms, "main", fail)
    await _pass(r)
    assert r.last_error and k.cancelled == ["a"]               # mm- on the blocked market only; never manual or arb


async def test_ok_pass_sends_nothing_extra(settings, demo_keys, strat):
    k = Kalshi()
    r = await _runner(settings, kalshi=k)
    await _seed(r, owner_sale())
    await _pass(r)
    assert k.cancelled == []                                   # the strategy itself cancels in a normal pass


async def test_failed_pass_without_block_sends_nothing(settings, demo_keys, strat, monkeypatch):
    k = Kalshi()
    r = await _runner(settings, kalshi=k)
    monkeypatch.setattr(strat.ms, "main", lambda: 1)
    await _pass(r)
    assert r.last_error and k.cancelled == []


# ---------------------------------------------------------------- arbitrage
def _op(*tickers):
    return SimpleNamespace(event="KXTEST-26NOV26", kind="NO", cost=1.0, profit=0.1,
                           legs=[(t, "ask", 0.5, 1.0) for t in tickers])


async def test_arb_set_with_a_blocked_leg_is_skipped_whole(settings, demo_keys, strat, monkeypatch):
    made = []
    r = await _runner(settings)
    r.kalshi_factory = lambda m: made.append(m)                # None: "no demo keys" if it ever got that far
    monkeypatch.setattr(r, "_arb_demo_ok", lambda gen: True)
    r._exit_blocked["demo"] = frozenset({TK})
    out = await asyncio.to_thread(r._arb_execute_sync, None, _op(TK2, TK), r._stop_gen, "demo-execute", {})
    assert out == "skipped: owner exit, a market you sold" and made == []
    bad = SimpleNamespace(event="E", kind="NO", cost=1.0, legs=[{"nope": 1}])
    out = await asyncio.to_thread(r._arb_execute_sync, None, bad, r._stop_gen, "demo-execute", {})
    assert out.startswith("skipped: owner exit block") and made == []
    out = await asyncio.to_thread(r._arb_execute_sync, None, _op(TK2), r._stop_gen, "demo-execute", {})
    assert made == ["demo"]                                    # an unblocked set goes on to the normal gates
    r._exit_blocked["demo"] = frozenset()
    made.clear()
    await asyncio.to_thread(r._arb_execute_sync, None, bad, r._stop_gen, "demo-execute", {})
    assert made == ["demo"]                                    # no block: legs are never inspected (as before)


async def test_arb_live_uses_the_live_set(settings, demo_keys, strat, monkeypatch):
    r = await _runner(settings)
    monkeypatch.setattr(r, "_arb_live_ok", lambda gen: True)
    r.kalshi_factory = lambda m: None
    r._exit_blocked["demo"] = frozenset({TK})
    out = await asyncio.to_thread(r._arb_execute_sync, None, _op(TK), r._stop_gen, "live", {})
    assert out == "skipped: no prod keys"                      # the demo block does not apply to live
    r._exit_blocked["live"] = frozenset({TK})
    out = await asyncio.to_thread(r._arb_execute_sync, None, _op(TK), r._stop_gen, "live", {})
    assert out == "skipped: owner exit, a market you sold"


async def test_executing_arb_scan_refreshes_a_stale_set(settings, demo_keys, strat, monkeypatch):
    r = await _runner(settings)
    calls = []
    real = r.refresh_exit_block

    async def spy(mode, **kw):
        calls.append((mode, kw.get("why")))
        return await real(mode, **kw)
    monkeypatch.setattr(r, "refresh_exit_block", spy)
    monkeypatch.setattr(r, "_arb_skip_reason", lambda: None)
    monkeypatch.setattr(r, "arb_exec_kind", lambda: "demo-execute")
    monkeypatch.setattr(r, "_arb_scan_sync", lambda *a, **k: [])
    await r.arb_scan()
    await r.arb_scan()                                         # refreshed moments ago: not again
    assert calls == [("demo", "arb")]
    monkeypatch.setattr(r, "arb_exec_kind", lambda: None)
    r._exit_block_tried.clear()
    await r.arb_scan()                                         # log-only scans never refresh
    assert calls == [("demo", "arb")]


# ---------------------------------------------------------------- Stop
async def test_stop_never_waits_for_a_hanging_block_refresh(settings, demo_keys, strat, monkeypatch):
    k = Kalshi()
    r = await _runner(settings, kalshi=k)
    gate = asyncio.Event()

    async def hang(*a, **kw):
        await gate.wait()
        return []
    monkeypatch.setattr(r.store, "list_fills", hang)
    await _seed(r)
    p = asyncio.create_task(r._pass("t"))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if r._exit_block_lock.locked():
            break
    assert r._exit_block_lock.locked()
    t0 = time.monotonic()
    res = await r.stop("owner")
    assert time.monotonic() - t0 < 2 and res["desired"] == "stopped"
    assert not p.done()                                        # the refresh still hangs; Stop did not wait
    gate.set()
    await p
    assert strat.h.mains == []                                 # the pass saw the Stop and sent nothing
