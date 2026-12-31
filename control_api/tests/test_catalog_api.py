"""GET /api/catalog: auth, shape, trading rows from the registry, read-only, store failure."""
from __future__ import annotations

import json
import re

import pytest

from control_api.services import catalog as cat
from control_api.services import strategies as strat

pytestmark = pytest.mark.asyncio
ENTRY = {"id": "example-edge-a", "name": "Example edge A", "stage": "testing", "tier": 1,
         "headline": "Example one-line verdict", "explainer": "Plain words about the example.",
         "updated": "2026-12-01", "order": 1}


async def test_requires_auth(env):
    assert (await env.client.get("/api/catalog")).status_code == 401


async def test_shape_empty_and_with_entries(env):
    r = await env.client.get("/api/catalog", headers=env.auth)
    assert r.status_code == 200
    j = r.json()
    assert set(j) == {"entries", "trading", "stages", "updated"}
    assert j["entries"] == [] and j["stages"] == cat.STAGES and j["stages"][0] == "idea"
    assert [t["id"] for t in j["trading"]] == ["maker", "arb"]
    for t in j["trading"]:
        assert set(t) == {"id", "name", "color", "stage", "tier", "headline", "explainer"}
        assert t["stage"] == "live" and t["headline"] and t["explainer"]
    await env.store.replace_catalog([ENTRY])
    j = (await env.client.get("/api/catalog", headers=env.auth)).json()
    assert [e["id"] for e in j["entries"]] == ["example-edge-a"] and j["updated"] == "2026-12-01"


def test_trading_rows_follow_registry():
    assert [t["id"] for t in cat.trading_rows()] == [s["id"] for s in strat.registry() if s["source"] == "bot"]


def test_blurbs_are_generic_public_wording():
    text = json.dumps([{k: v for k, v in b.items() if k in ("headline", "explainer")}
                       for b in cat.STRATEGY_BLURBS.values()]).lower()
    banned = "long" + "shot"  # built from parts so the word never appears in the public tree
    assert banned not in text and not re.search(r"\d", text.replace("100", ""))


async def test_read_only_and_no_write_methods(env):
    assert (await env.client.post("/api/catalog", headers=env.auth, json={})).status_code in (404, 405)
    assert (await env.client.put("/api/catalog", headers=env.auth, json={})).status_code in (404, 405)
    assert (await env.client.delete("/api/catalog", headers=env.auth)).status_code in (404, 405)


async def test_store_failure_is_503(env, monkeypatch):
    async def boom():
        raise RuntimeError("atlas down")
    monkeypatch.setattr(env.store, "list_catalog", boom)
    r = await env.client.get("/api/catalog", headers=env.auth)
    assert r.status_code == 503 and "atlas" not in r.text
