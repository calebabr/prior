"""Strategy catalog store (item D1): validation, atomic replace, ordering, copies, seed. Memory always; Mongo only
when TEST_MONGODB_URI is set (same pattern as test_store.py)."""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import pytest
import pytest_asyncio

from control_api.db import MemoryStore
from control_api.db import schemas as S
from control_api.db.seed import seed

pytestmark = pytest.mark.asyncio

_params = ["memory"] + (["mongo"] if os.environ.get("TEST_MONGODB_URI") else [])
EXAMPLE = json.loads((Path(S.__file__).with_name("catalog_example.json")).read_text(encoding="utf-8"))


@pytest_asyncio.fixture(params=_params)
async def store(request):
    if request.param == "memory":
        yield MemoryStore()
        return
    from control_api.db.mongo import MongoStore
    s = MongoStore(os.environ["TEST_MONGODB_URI"], "kalshi_test_" + uuid.uuid4().hex[:8])
    await s.ensure_indexes()
    yield s
    await s.client.drop_database(s.db.name)
    await s.close()


def entry(**kw):
    e = {"id": "x-1", "name": "X", "stage": "idea", "tier": 0, "headline": "h", "explainer": "e",
         "updated": "2026-12-31", "order": 1}
    e.update(kw)
    return e


async def test_empty_then_replace_and_order(store):
    assert await store.list_catalog() == []
    n = await store.replace_catalog([entry(id="b", order=2), entry(id="a", order=2), entry(id="c", order=1)])
    assert n == 3
    got = await store.list_catalog()
    assert [e["id"] for e in got] == ["c", "a", "b"]
    assert all("_id" not in e for e in got)


async def test_replace_is_full_replace_and_returns_copies(store):
    await store.replace_catalog([entry(id="a"), entry(id="b", order=2)])
    await store.replace_catalog([entry(id="z")])
    got = await store.list_catalog()
    assert [e["id"] for e in got] == ["z"]
    got[0]["name"] = "mutated"
    assert (await store.list_catalog())[0]["name"] == "X"
    assert await store.replace_catalog([]) == 0
    assert await store.list_catalog() == []


async def test_invalid_replace_leaves_old_catalog(store):
    await store.replace_catalog([entry(id="keep")])
    for bad in ([entry(), entry(id="x-1")], [entry(stage="nope")], [entry(extra=1)], "no", [entry(), 5]):
        with pytest.raises(ValueError):
            await store.replace_catalog(bad)
    assert [e["id"] for e in await store.list_catalog()] == ["keep"]


async def test_max_50(store):
    ok = [entry(id=f"e{i}", order=i) for i in range(50)]
    assert await store.replace_catalog(ok) == 50
    with pytest.raises(ValueError):
        await store.replace_catalog(ok + [entry(id="e50")])
    assert len(await store.list_catalog()) == 50


@pytest.mark.parametrize("kw", [
    {"id": "Bad Id"}, {"id": ""}, {"id": "a" * 41}, {"name": ""}, {"name": "n" * 61}, {"name": "<b>x</b>"},
    {"stage": "live2"}, {"tier": 3}, {"tier": True}, {"tier": "1"}, {"headline": "h" * 121},
    {"headline": "a <script> b"}, {"explainer": "e" * 601}, {"explainer": 5}, {"updated": "2026-13-01"},
    {"updated": "yesterday"}, {"order": 1.5}, {"order": True},
])
async def test_entry_rejects(kw):
    with pytest.raises(ValueError):
        S.normalize_catalog_entry(entry(**kw))


async def test_entry_missing_key_and_strip():
    e = entry()
    del e["tier"]
    with pytest.raises(ValueError):
        S.normalize_catalog_entry(e)
    out = S.normalize_catalog_entry(entry(name="  Spaced  ", headline=" h "))
    assert out["name"] == "Spaced" and out["headline"] == "h"
    assert set(out) == set(S.CATALOG_KEYS)


async def test_example_file_and_seed(store):
    assert len(EXAMPLE) == 3
    assert S.prepare_catalog(EXAMPLE)
    counts = await seed(store)
    assert counts["strategy_catalog"] == 3
    got = await store.list_catalog()
    assert [e["order"] for e in got] == [1, 2, 3]
    assert all(e["name"].startswith("Example edge") for e in got)


def test_id_with_trailing_newline_is_rejected():
    entry = {"id": "abc\n", "name": "A", "stage": "idea", "tier": 0, "headline": "h", "explainer": "e",
             "updated": "2026-12-31", "order": 1}
    try:
        S.normalize_catalog_entry(entry)
        assert False, "trailing newline must be rejected"
    except ValueError:
        pass
