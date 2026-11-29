"""The breaker confirms the owner's own trades before it trips (2026-11-28).

A market only the owner traded that Kalshi changed after (or within CLOCK_SLACK before) the last fills sync is
"pending" and counts in full, so a reading taken minutes after the owner's market settled could trip on the owner's
own loss. When a reading would trip, the runner now runs one forced, bounded, single-flight fills sync whose start
covers that change, then the fresh read, then recomputes. Anything failing, slow or unreadable keeps the trip.
All tickers, ids and amounts are synthetic."""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import timedelta

import pytest

from control_api import runner as rn
from control_api.services import breaker as bk

OWN = "KXDEMOOWN-26NOV28-T1"
BOT = "KXDEMOBOT-26NOV28-T2"


def pos(ticker, *, realized="0.0000", updated):
    return {"ticker": ticker, "exchange_index": 0, "total_traded_dollars": "1.0000", "position_fp": "0.00",
            "market_exposure_dollars": "0.0000", "realized_pnl_dollars": realized, "fees_paid_dollars": "0.0000",
            "last_updated_ts": updated.isoformat(), "netting_enabled": False}


def fill(ticker, *, source="you", by="order", fid, ts):
    return {"fill_id": fid, "ticker": ticker, "action": "buy", "side": "yes", "yes_price_dollars": "0.4000",
            "count_fp": "5.00", "is_taker": True, "env": "live", "source": source, "source_by": by,
            "strategy": None if source == "you" else "maker", "ts": ts}


def reader(positions, *, account=70.0, fail_balance=False, calls=None):
    """_read_breaker_kalshi fake: the ledger read, and the fresh read with balance (account)."""
    def read(env_, with_balance):
        if calls is not None:
            calls.append(with_balance)
        if with_balance and fail_balance:
            raise RuntimeError("kalshi down")
        return {"t": rn.utcnow(), "positions": [dict(p) for p in positions], "complete": True,
                "account": account if with_balance else None}
    return read


class Fetch:
    """_fetch_fills_sync fake (telemetry thread): nothing new from Kalshi; the stored fills already hold the owner's
    fills, so a successful sync only moves the watermark (the incident: the settlement was newer than the sync)."""

    def __init__(self, *, fail=False, gate: threading.Event | None = None, delay=0.0):
        self.fail, self.gate, self.delay = fail, gate, delay
        self.started: list = []

    def __call__(self, mode, since):
        self.started.append(rn.utcnow())
        if self.gate is not None:
            self.gate.wait(5)
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("kalshi fills down")
        return [], []


async def _setup(env, now, *, synced, fills):
    """Breaker on for live, the owner's fills stored, the last sync at `synced`, and a mark of 100 (ledger anchored
    on no markets) half an hour ago."""
    r = env.runner
    await env.store.upsert_fills(fills)
    r._pnl_gen += 1
    r._fills_synced["live"] = synced
    r.cloud.setdefault(bk.CLOUD_SETTINGS, {"live_enabled": True, "demo_enabled": False,
                                           "drawdown_frac": 0.15, "day_loss_frac": 0.10})
    r._read_breaker_kalshi = reader([])
    assert await r._breaker_observe("live", 100.0, now - timedelta(minutes=30), source="maker") is None
    return r


async def _audits(env, action="breaker.trip"):
    return [a for a in await env.store.list_audit(limit=500) if a["action"] == action]


def _alerts(env):
    return [a for a in env.runner.alerter.sent if a["title"].startswith(bk.ALERT_TITLE)]


def _incident(now):
    """The owner's market settled at a $30 loss 60 s ago, after the last sync (2 min ago): account 100 -> 70."""
    return [pos(OWN, realized="-30.0000", updated=now - timedelta(seconds=60))]


# ================================================================== the incident
@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [True, False])
async def test_an_own_trade_market_settled_after_the_last_sync_no_longer_trips(env, monkeypatch, confirm):
    now = rn.utcnow()
    r = await _setup(env, now, synced=now - timedelta(minutes=2),
                     fills=[fill(OWN, fid="o1", ts=now - timedelta(hours=2))])
    fetch = Fetch()
    r._fetch_fills_sync = fetch
    if not confirm:                                          # the behaviour before this fix: no confirm sync
        monkeypatch.setattr(bk, "confirm_need", lambda evidence: None)
    r._read_breaker_kalshi = reader(_incident(now))
    trip = await r._breaker_observe("live", 70.0, now, source="maker")
    if confirm:
        assert trip is None and not r.breaker_tripped()
        assert len(fetch.started) == 1 and r.fills_synced_utc("live") > now - timedelta(seconds=1)
        view = r.breaker_status(full=True)["envs"]["live"]
        assert view["manual_excluded"] == -30.0
        assert await _audits(env) == [] and _alerts(env) == []
    else:
        assert trip and r.breaker_tripped() and fetch.started == []          # the incident, reproduced


@pytest.mark.asyncio
async def test_arbitrage_reading_is_confirmed_the_same_way(env):
    now = rn.utcnow()
    r = await _setup(env, now, synced=now - timedelta(minutes=2),
                     fills=[fill(OWN, fid="o1", ts=now - timedelta(hours=2))])
    fetch = Fetch()
    r._fetch_fills_sync = fetch
    calls: list = []
    r._read_breaker_kalshi = reader(_incident(now), calls=calls)
    assert await r._breaker_observe("live", 70.0, now, source="arbitrage") is None
    assert not r.breaker_tripped() and len(fetch.started) == 1
    assert calls == [False, False]                           # arbitrage: evidence only, the reading itself is kept


@pytest.mark.asyncio
async def test_a_settlement_inside_the_clock_slack_waits_it_out_and_syncs_again(env, monkeypatch):
    monkeypatch.setattr(bk, "CLOCK_SLACK", timedelta(seconds=0.4))
    now = rn.utcnow()
    synced = now                                             # a sync started just now ...
    upd = now - timedelta(seconds=0.1)                       # ... 0.1 s after the owner's market settled
    r = await _setup(env, now, synced=synced, fills=[fill(OWN, fid="o1", ts=now - timedelta(hours=2))])
    fetch = Fetch()
    r._fetch_fills_sync = fetch
    r._read_breaker_kalshi = reader([pos(OWN, realized="-30.0000", updated=upd)])
    t0 = time.monotonic()
    assert await r._breaker_observe("live", 70.0, now, source="maker") is None
    assert not r.breaker_tripped()
    assert len(fetch.started) == 1 and fetch.started[0] >= upd + bk.CLOCK_SLACK      # the new sync covers it
    assert time.monotonic() - t0 < 2.0


@pytest.mark.asyncio
async def test_a_change_seen_only_by_the_fresh_read_gets_a_second_sync(env):
    now = rn.utcnow()
    r = await _setup(env, now, synced=now - timedelta(minutes=2),
                     fills=[fill(OWN, fid="o1", ts=now - timedelta(hours=2))])
    fetch = Fetch()
    r._fetch_fills_sync = fetch
    n = {"i": 0}
    ok = reader(_incident(now))

    def read(env_, with_balance):
        n["i"] += 1
        if n["i"] == 1:
            raise RuntimeError("first read down")           # no evidence at first: nothing to sync for yet
        return ok(env_, with_balance)
    r._read_breaker_kalshi = read
    assert await r._breaker_observe("live", 70.0, now, source="maker") is None
    assert not r.breaker_tripped() and len(fetch.started) == 1 and n["i"] == 3


# ================================================================== genuine losses still trip
@pytest.mark.asyncio
async def test_a_genuine_bot_loss_still_trips_and_the_audit_row_records_the_confirm(env):
    now = rn.utcnow()
    r = await _setup(env, now, synced=now - timedelta(minutes=2),
                     fills=[fill(OWN, fid="o1", ts=now - timedelta(hours=2)),
                            fill(BOT, source="bot", by="journal", fid="b1", ts=now - timedelta(hours=2))])
    fetch = Fetch()
    r._fetch_fills_sync = fetch
    # the bot's market lost $30; the owner's market also changed after the sync (flat): the sync runs, the trip stays
    r._read_breaker_kalshi = reader([pos(BOT, realized="-30.0000", updated=now - timedelta(seconds=60)),
                                     pos(OWN, realized="0.0000", updated=now - timedelta(seconds=60))])
    trip = await r._breaker_observe("live", 70.0, now, source="maker")
    assert trip and r.breaker_tripped() and len(fetch.started) == 1
    (row,) = await _audits(env)
    c = row["details"]["confirm"]
    assert c["result"] == "still_over" and c["syncs"] == 1 and c["sync"] == "synced" and c["ms"] < 15000
    assert len(_alerts(env)) == 1


@pytest.mark.asyncio
async def test_a_bot_only_loss_trips_without_waiting_for_a_sync(env):
    now = rn.utcnow()
    r = await _setup(env, now, synced=now - timedelta(minutes=2),
                     fills=[fill(BOT, source="bot", by="journal", fid="b1", ts=now - timedelta(hours=2))])
    fetch = Fetch()
    r._fetch_fills_sync = fetch
    r._read_breaker_kalshi = reader([pos(BOT, realized="-30.0000", updated=now - timedelta(seconds=60))])
    assert await r._breaker_observe("live", 70.0, now, source="maker")
    assert fetch.started == []                               # no non-bot market changed: no sync can help
    assert (await _audits(env))[0]["details"]["confirm"]["syncs"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["sync_failed", "sync_slow", "sync_in_flight", "read_failed", "sync_clock"])
async def test_anything_failing_keeps_the_trip_within_the_bound(env, monkeypatch, case):
    monkeypatch.setattr(rn.Runner, "BREAKER_CONFIRM_SYNC_S", 0.3)
    monkeypatch.setattr(rn.Runner, "BREAKER_CONFIRM_BUDGET_S", 0.6)
    now = rn.utcnow()
    synced = now - timedelta(minutes=2)
    r = await _setup(env, now, synced=synced, fills=[fill(OWN, fid="o1", ts=now - timedelta(hours=2))])
    gate = threading.Event()
    fetch = Fetch(fail=case == "sync_failed", gate=gate if case == "sync_slow" else None)
    r._fetch_fills_sync = fetch
    positions = _incident(now)
    if case == "sync_clock":                                 # Kalshi's clock far ahead of ours: cannot confirm in time
        positions = [pos(OWN, realized="-30.0000", updated=now + timedelta(seconds=30))]
    r._read_breaker_kalshi = reader(positions, fail_balance=case == "read_failed")
    held = case == "sync_in_flight"
    if held:
        await r._fills_lock.acquire()                        # a sync that began before the change never ends in time
    t0 = time.monotonic()
    try:
        trip = await r._breaker_observe("live", 70.0, now, source="maker")
        elapsed = time.monotonic() - t0
    finally:
        gate.set()
        if held:
            r._fills_lock.release()
    assert trip and r.breaker_tripped() and elapsed < 2.0
    (row,) = await _audits(env)
    assert row["details"]["confirm"]["result"] == case
    if case in ("sync_failed", "sync_in_flight", "sync_clock"):
        assert r.fills_synced_utc("live") == synced
    assert len(_alerts(env)) == 1


@pytest.mark.asyncio
async def test_a_sync_in_flight_that_began_too_early_is_waited_for_then_ours_runs(env):
    now = rn.utcnow()
    r = await _setup(env, now, synced=now - timedelta(minutes=2),
                     fills=[fill(OWN, fid="o1", ts=now - timedelta(hours=2))])
    fetch = Fetch()
    r._fetch_fills_sync = fetch
    r._read_breaker_kalshi = reader(_incident(now))
    await r._fills_lock.acquire()                            # someone else's sync, already running

    async def release():
        await asyncio.sleep(0.15)
        r._fills_lock.release()                              # it ends without moving the watermark
    rel = asyncio.create_task(release())
    assert await r._breaker_observe("live", 70.0, now, source="maker") is None
    await rel
    assert not r.breaker_tripped() and len(fetch.started) == 1


# ================================================================== Stop, shutdown, concurrency
@pytest.mark.asyncio
async def test_stop_during_the_confirm_returns_promptly_and_the_trip_is_still_recorded(env, monkeypatch):
    monkeypatch.setattr(rn.Runner, "BREAKER_CONFIRM_SYNC_S", 0.5)
    now = rn.utcnow()
    r = await _setup(env, now, synced=now - timedelta(minutes=2),
                     fills=[fill(OWN, fid="o1", ts=now - timedelta(hours=2)),
                            fill(BOT, source="bot", by="journal", fid="b1", ts=now - timedelta(hours=2))])
    gate = threading.Event()
    r._fetch_fills_sync = Fetch(gate=gate)
    r._read_breaker_kalshi = reader([pos(BOT, realized="-30.0000", updated=now - timedelta(seconds=60)),
                                     pos(OWN, realized="0.0000", updated=now - timedelta(seconds=60))])
    await r.start_trading(by="t")
    try:
        obs = asyncio.create_task(r._breaker_observe("live", 70.0, now, source="maker"))
        await asyncio.sleep(0.1)
        t0 = time.monotonic()
        resp = await asyncio.wait_for(env.client.post("/api/bot/stop", headers=env.auth), 3)
        assert resp.status_code == 200 and time.monotonic() - t0 < 1.0
        assert not obs.done()                                # the confirm sync is still waiting
        trip = await asyncio.wait_for(obs, 5)
    finally:
        gate.set()
    assert trip and r.breaker_tripped() and r.desired == "stopped"
    assert len(await _audits(env)) == 1 and len(_alerts(env)) == 1


@pytest.mark.asyncio
async def test_shutdown_ends_the_confirm_wait_and_keeps_the_trip(env, monkeypatch):
    monkeypatch.setattr(bk, "CLOCK_SLACK", timedelta(seconds=0.8))
    now = rn.utcnow()
    r = await _setup(env, now, synced=now, fills=[fill(OWN, fid="o1", ts=now - timedelta(hours=2))])
    fetch = Fetch()
    r._fetch_fills_sync = fetch
    r._read_breaker_kalshi = reader([pos(OWN, realized="-30.0000", updated=now)])   # needs a ~0.8 s slack wait
    obs = asyncio.create_task(r._breaker_observe("live", 70.0, now, source="maker"))
    await asyncio.sleep(0.1)
    r._shutting_down = True
    t0 = time.monotonic()
    try:
        trip = await asyncio.wait_for(obs, 3)
        assert time.monotonic() - t0 < 0.5                   # the slack wait ends at once, not after 0.8 s
    finally:
        r._shutting_down = False
    assert trip and fetch.started == []
    assert (await _audits(env))[0]["details"]["confirm"]["result"] == "sync_shutting_down"


@pytest.mark.asyncio
async def test_concurrent_maker_and_arbitrage_readings_give_one_trip(env, monkeypatch):
    now = rn.utcnow()
    r = await _setup(env, now, synced=now - timedelta(minutes=2),
                     fills=[fill(OWN, fid="o1", ts=now - timedelta(hours=2)),
                            fill(BOT, source="bot", by="journal", fid="b1", ts=now - timedelta(hours=2))])
    r._fetch_fills_sync = Fetch(delay=0.1)
    r._read_breaker_kalshi = reader([pos(BOT, realized="-30.0000", updated=now - timedelta(seconds=60)),
                                     pos(OWN, realized="0.0000", updated=now - timedelta(seconds=60))])
    stops: list = []
    real_stop = r.stop

    async def counting_stop(by):
        stops.append(by)
        return await real_stop(by=by)
    monkeypatch.setattr(r, "stop", counting_stop)
    a, b = await asyncio.gather(r._breaker_observe("live", 70.0, now, source="maker"),
                                r._breaker_observe("live", 70.0, now, source="arbitrage"))
    assert bool(a) != bool(b) and r.breaker_tripped()
    assert stops == ["breaker"] and len(await _audits(env)) == 1 and len(_alerts(env)) == 1


def test_confirm_need_is_the_newest_unsynced_non_bot_change_plus_the_slack():
    now = rn.utcnow()
    fl = [fill(OWN, fid="o1", ts=now), fill(BOT, source="bot", by="journal", fid="b1", ts=now)]
    newer, older = now - timedelta(seconds=10), now - timedelta(seconds=20)
    ev = bk.manual_evidence([pos(OWN, updated=newer), pos(BOT, updated=now), pos("KXDEMONEW-1", updated=older)], fl,
                            env="live", reading_utc=now, synced_utc=now - timedelta(minutes=1), complete=True)
    assert bk.confirm_need(ev) == newer + bk.CLOCK_SLACK      # the bot market never asks for a sync
    ev = bk.manual_evidence([pos(OWN, updated=now - timedelta(minutes=5))], fl, env="live", reading_utc=now,
                            synced_utc=now - timedelta(minutes=1), complete=True)
    assert bk.confirm_need(ev) is None and bk.confirm_need(None) is None


# ================================================================== what the confirm sync stores (BC-6)
class Returning(Fetch):
    """A fetch whose sync stores new fills."""

    def __init__(self, rows):
        super().__init__()
        self.rows = rows

    def __call__(self, mode, since):
        super().__call__(mode, since)
        return [dict(f) for f in self.rows], []


def _keep_labels(monkeypatch, r):
    async def lbl(fills, mode, since):
        return {d["fill_id"] for d in await r.store.list_fills(limit=1000, fields=("fill_id",))}
    monkeypatch.setattr(r, "_label_fills", lbl)


@pytest.mark.asyncio
async def test_a_confirm_sync_that_stores_a_bot_fill_keeps_the_trip(env, monkeypatch):
    now = rn.utcnow()
    r = await _setup(env, now, synced=now - timedelta(minutes=2),
                     fills=[fill(OWN, fid="o1", ts=now - timedelta(hours=2))])
    _keep_labels(monkeypatch, r)
    fetch = Returning([fill(OWN, source="bot", by="journal", fid="b9", ts=now - timedelta(seconds=90))])
    r._fetch_fills_sync = fetch
    r._read_breaker_kalshi = reader(_incident(now))
    assert await r._breaker_observe("live", 70.0, now, source="maker")      # the loss is not the owner's alone
    assert r.breaker_tripped() and len(fetch.started) == 1


@pytest.mark.asyncio
async def test_a_confirm_sync_that_stores_the_owners_first_fill_clears_the_reading(env, monkeypatch):
    now = rn.utcnow()
    r = await _setup(env, now, synced=now - timedelta(minutes=2), fills=[])
    _keep_labels(monkeypatch, r)
    fetch = Returning([fill(OWN, fid="o9", ts=now - timedelta(seconds=90))])
    r._fetch_fills_sync = fetch
    r._read_breaker_kalshi = reader(_incident(now))
    assert await r._breaker_observe("live", 70.0, now, source="maker") is None
    assert not r.breaker_tripped() and len(fetch.started) == 1
