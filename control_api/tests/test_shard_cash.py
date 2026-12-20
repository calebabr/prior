"""Cash sits on separate exchange shards: the alert, the status report and the arbitrage check."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from control_api import runner as rn
from control_api.services import riskgate

OUT = ("shard_short: KXDEMOA-1 shard=0 need=4.00 have=1.50\n"
       "shard_short: KXDEMOB-1 shard=3 need=2.00 have=0.00\n")


class Market:
    def __init__(self, shard=0, fail=False):
        self.shard, self.fail, self.reads = shard, fail, 0

    def get_market(self, ticker):
        self.reads += 1
        if self.fail:
            raise TimeoutError
        return {"ticker": ticker, "exchange_index": self.shard}


def bal(*dollars):
    return {"balance": 1, "balance_breakdown": [{"exchange_index": i, "balance": f"{d:.4f}"}
                                                for i, d in enumerate(dollars)]}


def test_report_keeps_the_emptiest_shard_and_counts():
    assert rn.parse_write_report(OUT)["shard_short"] == {"shard": 3, "need": 2.0, "have": 0.0, "count": 2}
    assert "shard_short" not in rn.parse_write_report("orders: kept=1 cancelled=0 placed=0\n")


def test_set_is_refused_only_when_its_own_shard_is_short():
    assert riskgate.shard_block(Market(0), bal(5, 100), 10, {"T"}) == "shard cash 5.00 < cost 10.00"
    assert riskgate.shard_block(Market(1), bal(5, 100), 10, {"T"}) is None
    assert riskgate.shard_block(Market(fail=True), bal(5, 100), 10, {"T"}) == "market shard unreadable"
    m = Market()
    assert riskgate.shard_block(m, bal(50, 100), 10, {"T"}) is None and m.reads == 0
    for none in ({"balance": 100}, {"balance_breakdown": []}, {}):
        assert riskgate.shard_block(m, none, 10, {"T"}) is None


@pytest.mark.asyncio
async def test_alert_is_sent_once_per_six_hours(monkeypatch):
    r = rn.Runner.__new__(rn.Runner)
    r._shard_alert_utc = r._order_alert_utc = r._paused_alert_utc = None
    r._order_alert_suppressed = r._shard_short_passes = 0
    sent = []

    async def send(title, body, **kw):
        sent.append((title, body))

    r._send_throttled = send
    t = datetime(2026, 1, 5, tzinfo=timezone.utc)
    await r._handle_write_report(OUT, "demo", t)
    await r._handle_write_report("", "demo", t)
    await r._handle_write_report(OUT, "demo", t)
    assert sent == []                                  # never two in a row yet
    for hours in (0, 1, 7):
        await r._handle_write_report(OUT, "demo", t + timedelta(hours=hours))
    assert len(sent) == 2 and sent[0][0].startswith("Order errors") and "$0.00" in sent[0][1]
