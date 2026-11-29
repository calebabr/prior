"""Security W3-1: the sale watcher's cost. A fills sync marks the stored data changed (`_pnl_gen`) only when it wrote a
new or changed fill or settlement, and the watcher re-reads the stored fills and re-matches only when some sync stored
a new owner fill or a settlement of a blocked market (or the set still needs a first clean computation or a retry).
A detected sale is still cancelled in the same tick; settlements still unblock. Synthetic tickers only."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from control_api.db import MemoryStore
from control_api.db import store as store_mod
from control_api.tests.test_exit_block import (TK, _runner, demo_keys, fx, owner_sale, strat)  # noqa: F401
from control_api.tests.test_exit_watch import Kalshi, _settle

pytestmark = pytest.mark.asyncio
UTC = timezone.utc


# ---------------------------------------------------------------- counted upserts
async def test_memory_counted_upserts_report_new_and_changed():
    s = MemoryStore()
    f = fx("b1", side="no", price=0.9, hours_ago=2)
    assert await s.upsert_fills_counted([dict(f)]) == (1, 0)
    assert await s.upsert_fills_counted([dict(f)]) == (0, 0)                 # same values: no change
    assert await s.upsert_fills_counted([dict(f, source="you")]) == (0, 1)   # a relabel is a change
    st = {"ticker": TK, "market_result": "no", "ts": datetime.now(UTC)}
    assert await s.upsert_settlements_counted([dict(st)]) == (1, 0)
    assert await s.upsert_settlements_counted([dict(st)]) == (0, 0)
    assert await s.upsert_fills_counted([]) == (0, 0)


async def test_base_store_counted_upsert_cannot_tell():
    class Plain(MemoryStore):
        upsert_fills_counted = store_mod.Store.upsert_fills_counted
    assert await Plain().upsert_fills_counted([fx("b1", side="no", price=0.9, hours_ago=1)]) == (1, None)


async def test_mongo_counted_upserts_use_modified_count():
    from control_api.db.mongo import MongoStore

    class Res:
        upserted_count, modified_count = 2, 3

    class Coll:
        async def bulk_write(self, ops, ordered=True):
            return Res()

    class Db:
        def __getitem__(self, n):
            return Coll()

    class Client:
        def __getitem__(self, n):
            return Db()
    ms = MongoStore("", client=Client())
    assert await ms.upsert_fills_counted([fx("b1", side="no", price=0.9, hours_ago=1)]) == (2, 3)
    assert await ms.upsert_settlements_counted([{"ticker": TK, "ts": datetime.now(UTC)}]) == (2, 3)
    assert await ms.upsert_fills_counted([]) == (0, 0)


# ---------------------------------------------------------------- the generation mark
def _fetch(r, fills=(), settlements=()):
    r._fetch_fills_sync = lambda mode, since: ([dict(f) for f in fills], [dict(s) for s in settlements])


async def _keep_labels(fills, mode, since, r):
    docs = await r.store.list_fills(limit=100000, fields=("fill_id",))
    return {d["fill_id"] for d in docs}


@pytest.fixture
def labels(monkeypatch):
    """Keep the fetched labels as given (the owner fill is already labelled `you`); return the stored ids."""
    def install(r):
        async def lbl(fills, mode, since):
            return await _keep_labels(fills, mode, since, r)
        monkeypatch.setattr(r, "_label_fills", lbl)
    return install


async def test_sync_bumps_the_generation_only_on_a_real_write(settings, demo_keys, strat, labels, monkeypatch):
    r = await _runner(settings)
    labels(r)
    f = fx("b1", side="no", price=0.9, hours_ago=2)
    _fetch(r, [f])
    g0 = r._pnl_gen
    assert (await r.sync_fills("demo", force=True))["wrote"] is True and r._pnl_gen == g0 + 1   # new fill
    assert (await r.sync_fills("demo", force=True))["wrote"] is False and r._pnl_gen == g0 + 1  # same fill again
    _fetch(r, [dict(f, fee_cost="0.0100")])
    await r.sync_fills("demo", force=True)
    assert r._pnl_gen == g0 + 2                                                 # a changed fill
    _fetch(r, [], [{"ticker": TK, "market_result": "no", "ts": datetime.now(UTC)}])
    await r.sync_fills("demo", force=True)
    assert r._pnl_gen == g0 + 3                                                 # a new settlement

    async def no_count(rows):
        raise NotImplementedError
    monkeypatch.setattr(r.store, "upsert_fills_counted", no_count)              # a store that cannot tell
    _fetch(r, [f])
    await r.sync_fills("demo", force=True)
    assert r._pnl_gen == g0 + 4

    async def boom(rows):
        raise RuntimeError("atlas down")
    monkeypatch.setattr(r.store, "upsert_settlements_counted", boom)            # failed part way: counts as changed
    await r.sync_fills("demo", force=True)
    assert r._pnl_gen == g0 + 5


# ---------------------------------------------------------------- the watcher
def _block_read(kw):
    from control_api.services import pnl as pnlsvc
    return kw.get("fields") == pnlsvc.PAIR_FILL_FIELDS and kw.get("since") is not None


class Counting:
    def __init__(self, store):
        self.inner, self.fill_reads = store, 0

    def __getattr__(self, n):
        return getattr(self.inner, n)

    async def list_fills(self, **kw):
        if _block_read(kw):                                  # the rebuy block's stored read (not label reads)
            self.fill_reads += 1
        return await self.inner.list_fills(**kw)


async def _watch_runner(settings, labels, k=None):
    r = await _runner(settings, kalshi=k or Kalshi())
    r.store = Counting(r.store)
    r.fills_on_demand = True
    labels(r)
    return r


async def test_idle_ticks_do_no_stored_read_and_a_sale_cancels_in_the_same_tick(settings, demo_keys, strat, labels):
    k = Kalshi()
    r = await _watch_runner(settings, labels, k)
    bot = fx("b1", side="no", price=0.9, hours_ago=3)
    _fetch(r, [bot])
    await r.exit_watch_tick()                                # first clean computation
    assert r.store.fill_reads == 1 and r.exit_blocked() == []
    for _ in range(5):                                       # bot fills only, nothing new: no stored read, no match
        await r.exit_watch_tick()
    _fetch(r, [bot, fx("b2", side="no", price=0.9, hours_ago=0.5, ticker="KXTEST-26NOV26-C")])
    await r.exit_watch_tick()                                # a new BOT fill cannot block: still no stored read
    assert r.store.fill_reads == 1 and k.reads == []
    _fetch(r, owner_sale())                                  # the owner sells
    await r.exit_watch_tick()
    await _settle()
    assert r.store.fill_reads == 2 and r.exit_blocked() == [TK] and k.cancelled == ["a"]
    await r.exit_watch_tick()
    assert r.store.fill_reads == 2                           # the same sale fetched again: known, no re-read


async def test_settlement_of_a_blocked_market_unblocks_via_the_watcher(settings, demo_keys, strat, labels):
    r = await _watch_runner(settings, labels)
    sale = owner_sale()                                      # the same fills each time (fixed times)
    _fetch(r, sale)
    await r.exit_watch_tick()
    assert r.exit_blocked() == [TK]
    _fetch(r, sale, [{"ticker": "KXTEST-26NOV26-Q", "market_result": "no", "ts": datetime.now(UTC)}])
    n = r.store.fill_reads
    await r.exit_watch_tick()
    assert r.store.fill_reads == n                           # another market's settlement: nothing to redo
    _fetch(r, sale, [{"ticker": TK, "market_result": "no", "ts": datetime.now(UTC)}])
    await r.exit_watch_tick()
    assert r.exit_blocked() == [] and r.store.fill_reads == n + 1


async def test_stored_read_failure_is_retried_on_the_next_tick(settings, demo_keys, strat, labels, monkeypatch):
    r = await _watch_runner(settings, labels)
    _fetch(r, owner_sale())
    real = r.store.inner.list_fills
    fails = {"n": 1}

    async def flaky(**kw):
        if _block_read(kw) and fails["n"]:
            fails["n"] -= 1
            raise RuntimeError("atlas down")
        return await real(**kw)
    monkeypatch.setattr(r.store.inner, "list_fills", flaky)
    await r.exit_watch_tick()
    assert r.exit_blocked() == [] and "fills read" in r.exit_block_state["demo"]["error"]
    await _settle()
    assert r.alerter.titles("Rebuy block may be incomplete")      # still counts as uncertain
    await r.exit_watch_tick()                                       # retried although nothing new was synced
    assert r.exit_blocked() == [TK]


async def test_owner_fill_stored_by_a_slow_sync_is_seen_by_the_next_tick(settings, demo_keys, strat, labels,
                                                                         monkeypatch):
    from control_api import runner as runmod
    monkeypatch.setattr(runmod, "EXIT_BLOCK_SYNC_WAIT_S", 0.02)
    k = Kalshi()
    r = await _watch_runner(settings, labels, k)
    _fetch(r, [fx("b1", side="no", price=0.9, hours_ago=3)])
    await r.exit_watch_tick()                                       # clean computation
    gate = asyncio.Event()
    real = r._sync_fills_locked

    async def slow(mode, now):
        await gate.wait()
        return await real(mode, now)
    monkeypatch.setattr(r, "_sync_fills_locked", slow)
    _fetch(r, owner_sale())
    await r.exit_watch_tick()                                       # the tick gives up waiting for the sync
    assert r.exit_blocked() == []
    gate.set()
    for _ in range(200):                                            # the slow sync finishes (telemetry thread)
        await asyncio.sleep(0.01)
        if not r.fills_sync_busy():
            break
    assert not r.fills_sync_busy() and "demo" in r._exit_block_dirty
    monkeypatch.setattr(r, "_sync_fills_locked", real)
    await r.exit_watch_tick()                                       # the sale is stored now (already known)
    assert r.exit_blocked() == [TK] and k.cancelled == ["a"]


async def test_a_waiting_refresh_reuses_the_loading_refresh(settings, demo_keys, strat, monkeypatch):
    """W3-2: a pass that waits for the leadership's first (loading) refresh uses its result; no second refresh."""
    r = await _runner(settings)
    await r.store.save_exit_blocks("demo", [TK])
    real = r._refresh_exit_block_locked
    gate, calls = asyncio.Event(), []

    async def slow(*a, **k):
        calls.append(1)
        await gate.wait()
        return await real(*a, **k)
    monkeypatch.setattr(r, "_refresh_exit_block_locked", slow)
    first = asyncio.create_task(r.refresh_exit_block("demo", why="leader"))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(r.refresh_exit_block("demo"))
    await asyncio.sleep(0.05)
    gate.set()
    assert await first == frozenset({TK}) and await second == frozenset({TK}) and calls == [1]


async def test_part_way_write_of_an_owner_sale_is_seen_by_the_next_tick(settings, demo_keys, strat, labels,
                                                                        monkeypatch):
    """W3-4: the sale fill is stored, then the sync fails. The next sync knows that fill, so only the mark the
    failed sync left makes the watcher read it."""
    k = Kalshi()
    r = await _watch_runner(settings, labels, k)
    _fetch(r, [fx("b1", side="no", price=0.9, hours_ago=3)])
    await r.exit_watch_tick()                                       # clean computation
    real = r.store.inner.upsert_settlements_counted

    async def boom(rows):
        raise RuntimeError("atlas down")
    monkeypatch.setattr(r.store.inner, "upsert_settlements_counted", boom)
    sale = owner_sale()
    _fetch(r, sale)
    assert (await r.sync_fills("demo", force=True))["synced"] is False
    assert "demo" in r._exit_block_dirty
    monkeypatch.setattr(r.store.inner, "upsert_settlements_counted", real)
    await r.exit_watch_tick()
    await _settle()
    assert r.exit_blocked() == [TK] and k.cancelled == ["a"]


async def test_relabel_to_owner_marks_the_env_for_the_watcher(settings, demo_keys, strat, labels, monkeypatch):
    """W3-4: the label backfill can turn a stored fill into the owner's own."""
    from control_api.services import strategies as strat_mod
    r = await _watch_runner(settings, labels)
    await r.store.upsert_fills([dict(fx("b1", side="no", price=0.9, hours_ago=2), source=None)])
    monkeypatch.setattr(strat_mod, "merge_label",
                        lambda f, label: {"source": strat_mod.YOU, "source_by": "order"})
    r._exit_block_dirty.clear()
    res = await r.backfill_sources()
    assert res["you"] == 1 and r._exit_block_dirty == {"demo"}
