"""Rebuy block, wave 3: the sale watcher (about every 60 s the leader refreshes the blocked set and cancels the bot's
resting mm- bids on a newly blocked market at once; reads and cancels only) and the persisted set (one exit_blocks
doc per env; union of stored and computed, only a settlement unblocks). Synthetic tickers only; no real sleeps for
the 60 s cadence."""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timezone

import pytest

from control_api import runner as runmod
from control_api.db import MemoryStore
from control_api.db import schemas as S
from control_api.services import botfiles
from control_api.tests.test_exit_block import (TK, TK2, Alerter, _pass, _runner, _seed, demo_keys,  # noqa: F401
                                               owner_sale, strat)

pytestmark = pytest.mark.asyncio
UTC = timezone.utc


class Kalshi:
    """Resting orders: our maker bid on TK and TK2, a manual order and an arb order on TK. Cancels are recorded and
    leave the order resting (so a later round can be observed); `fail` makes the next N cancels raise; `gate` makes
    the watcher's reads hang (only on the exit-watch pool)."""

    def __init__(self):
        self.cancelled, self.reads, self.fail, self.gate = [], [], 0, None
        self.orders = [{"order_id": "a", "client_order_id": "mm-1", "ticker": TK},
                       {"order_id": "b", "client_order_id": "mm-2", "ticker": TK2},
                       {"order_id": "c", "client_order_id": "manual-1", "ticker": TK},
                       {"order_id": "d", "client_order_id": "arb-1", "ticker": TK}]

    def get_orders(self, status=None):
        name = threading.current_thread().name
        self.reads.append(name)
        if self.gate is not None and name.startswith("exitwatch"):
            self.gate.wait(10)
        return list(self.orders)

    def cancel_order(self, order_id, market_ticker=None):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("cancel failed")
        self.cancelled.append(order_id)


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def _blocked_runner(settings, k=None, store=None):
    r = await _runner(settings, kalshi=k or Kalshi(), store=store)
    await _seed(r, owner_sale())
    return r


# ---------------------------------------------------------------- the store
async def test_memory_store_exit_blocks_shape():
    s = MemoryStore()
    assert await s.get_exit_blocks("demo") == [] and await s.get_exit_blocks("live") == []
    got = await s.save_exit_blocks("demo", [TK2, TK, TK, 5, None, "bad ticker!", "x" * 80])
    assert got == [TK, TK2] and await s.get_exit_blocks("demo") == [TK, TK2]
    assert await s.get_exit_blocks("live") == []                   # demo and live apart
    await s.save_exit_blocks("demo", [f"KXTEST-26NOV26-{i:04d}" for i in range(S.EXIT_BLOCKS_MAX + 50)])
    assert len(await s.get_exit_blocks("demo")) == S.EXIT_BLOCKS_MAX
    for bad in ("prod", None, ""):
        with pytest.raises(ValueError):
            await s.get_exit_blocks(bad)
        with pytest.raises(ValueError):
            await s.save_exit_blocks(bad, [TK])


async def test_mongo_store_exit_blocks_offline_and_older_docs_read_empty():
    from control_api.db.mongo import MongoStore
    docs = {}

    class Coll:
        def __init__(self, name):
            self.name = name

        async def find_one(self, q, proj=None, **kw):
            return docs.get((self.name, q["_id"]))

        async def replace_one(self, q, doc, upsert=False):
            assert upsert and set(doc) == {"_id", "tickers", "updated_utc"}
            docs[(self.name, q["_id"])] = dict(doc)

    class Db:
        def __getitem__(self, n):
            return Coll(n)

    class Client:
        def __getitem__(self, n):
            return Db()

    ms = MongoStore("", client=Client())
    assert await ms.get_exit_blocks("live") == []                  # no doc
    assert await ms.save_exit_blocks("live", [TK, 3]) == [TK]
    assert docs[(S.EXIT_BLOCKS, "live")]["tickers"] == [TK]
    docs[(S.EXIT_BLOCKS, "demo")] = {"_id": "demo"}                # an older / odd doc
    assert await ms.get_exit_blocks("demo") == []
    docs[(S.EXIT_BLOCKS, "demo")] = {"_id": "demo", "tickers": "not a list"}
    assert await ms.get_exit_blocks("demo") == []
    assert S.EXIT_BLOCKS in S.COLLECTIONS


# ---------------------------------------------------------------- persistence
async def test_set_is_saved_per_env_and_settlement_clears_it(settings, demo_keys, strat):
    r = await _blocked_runner(settings)
    await _pass(r)
    await _settle()
    assert await r.store.get_exit_blocks("demo") == [TK] and await r.store.get_exit_blocks("live") == []
    await _seed(r, settlements=[{"ticker": TK, "market_result": "no", "ts": datetime.now(UTC)}])
    await _pass(r)
    await _settle()
    assert await r.store.get_exit_blocks("demo") == [] and r.exit_blocked() == []


async def test_restart_uses_the_stored_set_even_without_the_fills(settings, demo_keys, strat, monkeypatch):
    r = await _blocked_runner(settings)
    await _pass(r)
    await _settle()
    await r.lease.release(handover=None)
    store = r.store

    async def no_fills(*a, **k):
        return []
    monkeypatch.setattr(store, "list_fills", no_fills)         # e.g. the fills aged out of the read window
    r2 = await _runner(settings, store=store)
    await _pass(r2)
    assert strat.h.mains[-1] == frozenset({TK}) and r2.exit_blocked() == [TK]
    assert not r2.alerter.titles("Not rebuying a market you sold")    # already known: no second notification


async def test_takeover_rereads_the_stored_set(settings, demo_keys, strat):
    r = await _runner(settings)
    await _pass(r)
    assert r._exit_block_loaded == {"demo"}
    await r.store.save_exit_blocks("demo", [TK2])               # another instance blocked TK2 meanwhile
    await r._become_leader()
    assert r._exit_block_loaded == set()                        # a new leadership reads it again
    await _pass(r)
    assert strat.h.mains[-1] == frozenset({TK2})


async def test_failed_load_never_blocks_the_pass_alerts_and_never_overwrites(settings, demo_keys, strat,
                                                                            monkeypatch):
    store = MemoryStore()
    await store.save_exit_blocks("demo", [TK2])
    r = await _runner(settings, store=store)
    real_get = store.get_exit_blocks
    saves = []

    async def boom(env):
        raise RuntimeError("atlas down")

    async def save(env, tickers):
        saves.append((env, list(tickers)))
    monkeypatch.setattr(store, "get_exit_blocks", boom)
    monkeypatch.setattr(store, "save_exit_blocks", save)
    await _seed(r, owner_sale())
    await _pass(r)
    await _settle()
    assert strat.h.mains == [frozenset({TK})] and r.last_error is None
    assert len(r.alerter.titles("Rebuy block may be incomplete")) == 1
    assert saves == []                                          # what could not be read is never overwritten
    monkeypatch.setattr(store, "get_exit_blocks", real_get)    # the store is back: loaded, merged, saved
    await _pass(r)
    await _settle()
    assert strat.h.mains[-1] == frozenset({TK, TK2}) and saves == [("demo", [TK, TK2])]
    assert len(r.alerter.titles("Rebuy block may be incomplete")) == 1


async def test_failed_save_is_retried(settings, demo_keys, strat, monkeypatch):
    r = await _blocked_runner(settings)
    real = r.store.save_exit_blocks
    calls = []

    async def flaky(env, tickers):
        calls.append(env)
        if len(calls) == 1:
            raise RuntimeError("atlas down")
        return await real(env, tickers)
    monkeypatch.setattr(r.store, "save_exit_blocks", flaky)
    await _pass(r)
    await _settle()
    assert await real.__self__.get_exit_blocks("demo") == []
    await r.exit_watch_tick()                                   # the next tick retries the save
    await _settle()
    assert await r.store.get_exit_blocks("demo") == [TK] and len(calls) == 2


async def test_non_leader_or_lost_lease_never_writes(settings, demo_keys, strat, monkeypatch):
    r = await _blocked_runner(settings)
    monkeypatch.setattr(r, "_fence_ok", lambda **k: False)      # lease lost after the refresh started
    await r.refresh_exit_block("demo")
    await _settle()
    assert await r.store.get_exit_blocks("demo") == [] and r.exit_blocked("demo") == [TK]
    r._leader_ready = False
    r._exit_blocked["demo"] = frozenset({TK, TK2})
    r._exit_block_persist("demo")
    await _settle()
    assert await r.store.get_exit_blocks("demo") == []


async def test_memory_set_is_bounded(settings, demo_keys, strat, monkeypatch):
    monkeypatch.setattr(runmod, "EXIT_BLOCK_MAX", 3)
    r = await _blocked_runner(settings)
    r._exit_blocked["demo"] = frozenset(f"KXTEST-26NOV26-Z{i}" for i in range(5))
    r._exit_block_loaded.add("demo")
    got = await r.refresh_exit_block("demo")
    assert len(got) == 3 and TK in got                          # the market the fills still show is kept first


async def test_unloaded_env_waits_for_a_running_refresh(settings, demo_keys, strat):
    r = await _runner(settings)
    await r.store.save_exit_blocks("demo", [TK])
    await r._exit_block_lock.acquire()

    async def release():
        await asyncio.sleep(0.05)
        r._exit_block_lock.release()
    asyncio.create_task(release())
    got = await r.refresh_exit_block("demo")                    # waited, then loaded the stored set itself
    assert got == frozenset({TK})


# ---------------------------------------------------------------- the watcher
async def test_tick_cancels_bot_bids_on_a_newly_blocked_market_at_once(settings, demo_keys, strat):
    k = Kalshi()
    r = await _blocked_runner(settings, k)
    res = await r.exit_watch_tick()
    await _settle()
    assert res["ran"] and k.cancelled == ["a"]                  # our mm- bid only; never manual or arb
    assert r._exit_watch_pending["demo"] == {}
    assert len(r.alerter.titles("Not rebuying a market you sold")) == 1
    n = len(k.reads)
    await r.exit_watch_tick()
    await _settle()
    assert k.cancelled == ["a"] and len(k.reads) == n            # nothing pending: no Kalshi order reads
    assert len(r.alerter.titles("Not rebuying a market you sold")) == 1


async def test_tick_skips_when_nothing_trades_stopping_or_standby(settings, demo_keys, strat):
    k = Kalshi()
    r = await _blocked_runner(settings, k)
    r.desired = "stopped"
    assert (await r.exit_watch_tick())["reason"] == "not_running"
    r.desired = "running"
    r._stopping = 1
    assert (await r.exit_watch_tick())["reason"] == "stopping"
    r._stopping = 0
    r._leader_ready = False
    assert (await r.exit_watch_tick())["reason"] == "standby"
    assert k.reads == [] and k.cancelled == [] and r.exit_blocked() == []


async def test_arbitrage_running_alone_is_watched(settings, demo_keys, strat, monkeypatch):
    r = await _blocked_runner(settings)
    r.desired, r.arb_desired = "stopped", "running"
    monkeypatch.setattr(r, "arb_exec_kind", lambda: "demo-execute")
    assert r._exit_watch_envs() == ["demo"]
    monkeypatch.setattr(r, "arb_exec_kind", lambda: None)       # log-only arbitrage places nothing: not watched
    assert r._exit_watch_envs() == []


async def test_lost_lease_sends_nothing_and_retries_later(settings, demo_keys, strat, monkeypatch):
    k = Kalshi()
    r = await _blocked_runner(settings, k)
    monkeypatch.setattr(r, "_fence_ok", lambda **kw: False)
    await r.exit_watch_tick()
    assert k.reads == [] and k.cancelled == [] and TK in r._exit_watch_pending["demo"]
    monkeypatch.setattr(r, "_fence_ok", lambda **kw: True)
    await r.exit_watch_tick()
    assert k.cancelled == ["a"] and r._exit_watch_pending["demo"] == {}


async def test_failed_cancel_is_retried_until_it_succeeds(settings, demo_keys, strat):
    k = Kalshi()
    k.fail = 2
    r = await _blocked_runner(settings, k)
    await r.exit_watch_tick()
    await r.exit_watch_tick()
    assert k.cancelled == [] and TK in r._exit_watch_pending["demo"]
    await r.exit_watch_tick()
    assert k.cancelled == ["a"] and r._exit_watch_pending["demo"] == {}


async def test_market_blocked_during_a_pass_is_cleared_after_that_pass(settings, demo_keys, strat):
    k = Kalshi()
    r = await _blocked_runner(settings, k)
    await r._pass_lock.acquire()                                # a pass is running and holds the old set
    try:
        await r.exit_watch_tick()
        assert k.cancelled == ["a"]                            # cancelled at once all the same
        assert TK in r._exit_watch_pending["demo"]             # but not final: the pass may still bid there
        await r.exit_watch_tick()
        assert TK in r._exit_watch_pending["demo"]
    finally:
        r._pass_lock.release()
    r.last_pass_started_utc = None
    await r._pass("t")                                          # that pass ends: the watcher clears again at once
    for _ in range(50):
        await asyncio.sleep(0.01)
        if not r._exit_watch_pending["demo"]:
            break
    assert r._exit_watch_pending["demo"] == {} and k.cancelled.count("a") >= 2


async def test_pass_is_never_delayed_by_a_running_tick(settings, demo_keys, strat):
    r = await _blocked_runner(settings)
    r._exit_block_loaded.add("demo")
    async with r._exit_watch_lock, r._exit_block_lock:          # a tick mid-refresh
        t0 = time.monotonic()
        r.last_pass_started_utc = None
        await r._pass("t")
        assert time.monotonic() - t0 < 1.0 and strat.h.mains


async def test_ticks_never_overlap(settings, demo_keys, strat):
    r = await _blocked_runner(settings)
    async with r._exit_watch_lock:
        assert await r.exit_watch_tick() == {"ran": False, "reason": "busy"}


async def test_older_strategy_without_the_hook_is_still_watched(settings, demo_keys, bot_paths, monkeypatch):
    ms = botfiles.strategy()
    for name in ("set_blocked_markets", "clear_blocked_markets"):
        monkeypatch.delattr(ms, name, raising=False)
    k = Kalshi()
    r = await _blocked_runner(settings, k)
    await r.exit_watch_tick()
    assert k.cancelled == ["a"]


async def test_stop_is_fast_while_the_watcher_hangs(settings, demo_keys, strat, monkeypatch):
    monkeypatch.setattr(runmod, "EXIT_BLOCK_CANCEL_TIMEOUT_S", 0.5)
    k = Kalshi()
    k.gate = threading.Event()
    r = await _blocked_runner(settings, k)
    tick = asyncio.create_task(r.exit_watch_tick())
    for _ in range(100):
        await asyncio.sleep(0.01)
        if any(n.startswith("exitwatch") for n in k.reads):
            break
    assert any(n.startswith("exitwatch") for n in k.reads)     # the watcher's read hangs on its own pool
    t0 = time.monotonic()
    res = await r.stop("owner")
    took = time.monotonic() - t0
    assert took < 2 and res["desired"] == "stopped" and "a" in k.cancelled   # Stop's own cancel, own pool
    assert (await asyncio.wait_for(tick, 3))["ran"]            # the tick ended at its bound
    assert (await r.exit_watch_tick())["reason"] in ("stopping", "not_running")   # stopped: never runs
    assert not any(r._exit_watch_pending.values())             # Stop cancelled our bids; nothing left to chase
    k.gate.set()


async def test_loop_cadence_and_clean_shutdown(settings, demo_keys, strat, monkeypatch):
    monkeypatch.setattr(runmod, "EXIT_WATCH_EVERY_S", 0)
    r = await _runner(settings)
    ticks = []

    async def tick(**kw):
        ticks.append(1)
        if len(ticks) == 2:
            raise RuntimeError("one bad tick never ends the loop")
        return {"ran": True}
    monkeypatch.setattr(r, "exit_watch_tick", tick)
    task = asyncio.create_task(r._exit_watch_loop())
    r._tasks.append(task)
    for _ in range(50):
        await asyncio.sleep(0)
        if len(ticks) >= 3:
            break
    assert len(ticks) >= 3 and not task.done()
    await r.shutdown()
    assert task.done()
    with pytest.raises(RuntimeError):
        r._exit_watch_executor.submit(lambda: None)            # its pool is shut down
