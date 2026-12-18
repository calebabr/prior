"""A new high-water mark has to hold before it counts (one double-counted reading once set a false one)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from control_api.services import breaker as bk

T0 = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)
SET = {"live_enabled": True, "demo_enabled": False, "drawdown_frac": 0.10, "day_loss_frac": 0.05}


def run(readings, state=None):
    state, res = state or bk.empty_state(), None
    for minute, equity in readings:
        res = bk.evaluate(SET, state, "live", equity, T0 + timedelta(minutes=minute))
        state = res["state"]
    return state, res


def live(state):
    return state["envs"]["live"]


def test_one_inflated_reading_neither_raises_the_mark_nor_trips():
    state, res = run([(0, 100.0), (10, 100.0), (20, 119.0), (30, 100.0), (60, 100.0)])
    assert res["trip"] is None and live(state)["hwm"] == 100.0 and "cand" not in live(state)


def test_a_high_that_holds_raises_the_mark_to_its_lowest_reading():
    state, _ = run([(0, 100.0), (10, 120.0), (20, 112.0)])
    assert live(state)["hwm"] == 100.0 and live(state)["cand"] == 112.0
    state, _ = run([(30, 115.0)], state)
    assert live(state)["hwm"] == 112.0 and live(state)["cand"] == 115.0


def test_readings_close_together_do_not_confirm():
    state, _ = run([(0, 100.0), (1, 120.0), (2, 120.0), (3, 120.0)])
    assert live(state)["hwm"] == 100.0


def test_a_real_loss_still_trips_on_the_first_reading():
    _, res = run([(0, 100.0), (10, 89.0)])
    assert res["trip"] is not None


def test_an_unconfirmed_high_does_not_seed_the_day_start():
    # 14 h after T0 is the next New York day; the previous reading is recent and inflated
    state, res = run([(0, 100.0), (13 * 60 + 55, 130.0), (14 * 60 + 5, 100.0)])
    assert res["trip"] is None and live(state)["day_start_equity"] == 100.0


def test_candidate_round_trips_and_older_state_loads():
    state, _ = run([(0, 100.0), (10, 120.0)])
    back, warnings = bk.normalize_state(bk.encode_state(state))
    assert warnings == [] and live(back)["cand"] == 120.0 and live(back)["cand_utc"] == live(state)["cand_utc"]
    state, _ = run([(20, 119.0), (30, 118.0)], back)
    assert live(state)["hwm"] == 118.0
    old, warnings = bk.normalize_state({"envs": {"live": {"hwm": 100.0, "cand": "x"}}})
    assert warnings == [] and live(old)["hwm"] == 100.0 and "cand" not in live(old)


def test_acknowledge_drops_the_candidate():
    state, _ = run([(0, 100.0), (10, 120.0)])
    assert "cand" not in live(bk.acknowledge(state))


def test_two_bad_readings_around_a_gap_do_not_set_the_mark():
    state, res = run([(0, 126.0), (65, 151.0), (90, 151.0), (100, 126.5)])
    assert res["trip"] is None and live(state)["hwm"] == 126.5      # the third reading is real: it counts


def test_an_older_reading_does_not_drop_the_held_low():
    state, _ = run([(0, 100.0), (45, 105.0), (44, 150.0), (65, 150.0)])
    assert live(state)["hwm"] == 105.0


def test_a_day_start_capped_at_midnight_follows_the_mark_once_it_holds():
    s = {**SET, "drawdown_frac": 0.30}
    state, res = bk.empty_state(), None
    # minute 830 is 23:50 New York; the gain lands then and is confirmed after midnight
    for minute, equity in [(825, 100.0), (835, 130.0), (845, 130.0)]:
        state = bk.evaluate(s, state, "live", equity, T0 + timedelta(minutes=minute))["state"]
    assert live(state)["day_start_equity"] == 100.0 and live(state)["day_seed"] == 130.0
    state = bk.normalize_state(bk.encode_state(state))[0]
    state = bk.evaluate(s, state, "live", 130.0, T0 + timedelta(minutes=856))["state"]
    assert live(state)["hwm"] == 130.0 and live(state)["day_start_equity"] == 130.0 and "day_seed" not in live(state)
    res = bk.evaluate(s, state, "live", 123.0, T0 + timedelta(minutes=900))
    assert res["trip"]["reason"] == "day_loss"
