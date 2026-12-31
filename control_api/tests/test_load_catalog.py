"""Owner loader CLI: validation, --dry-run writes nothing, replace goes through the store."""
from __future__ import annotations

import json

import pytest

from control_api.db import MemoryStore
from control_api.tools import load_catalog as lc

GOOD = {"id": "example-edge-a", "name": "Example edge A", "stage": "idea", "tier": 0, "headline": "h",
        "explainer": "e", "updated": "2026-12-01", "order": 1}


def _write(tmp_path, doc):
    p = tmp_path / "cat.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    return str(p)


def test_dry_run_valid_and_object_form(tmp_path, capsys):
    assert lc.main([_write(tmp_path, [GOOD]), "--dry-run"]) == 0
    assert lc.main([_write(tmp_path, {"entries": [GOOD]}), "--dry-run"]) == 0
    assert "dry run" in capsys.readouterr().out


@pytest.mark.parametrize("doc", [[{**GOOD, "stage": "nope"}], [{**GOOD, "id": "Bad Id"}], [GOOD, GOOD],
                                 [{**GOOD, "extra": 1}], {"x": 1}, [GOOD] * 51, [{**GOOD, "name": "<b>x</b>"}]])
def test_invalid_rejected(tmp_path, doc, capsys):
    assert lc.main([_write(tmp_path, doc), "--dry-run"]) == 2
    assert "error:" in capsys.readouterr().err


def test_missing_and_bad_json(tmp_path, capsys):
    assert lc.main([str(tmp_path / "nope.json"), "--dry-run"]) == 2
    p = tmp_path / "b.json"
    p.write_text("{", encoding="utf-8")
    assert lc.main([str(p), "--dry-run"]) == 2


def test_load_replaces_in_store(tmp_path, capsys):
    import asyncio
    store = MemoryStore()
    assert lc.main([_write(tmp_path, [GOOD]), "--dry-run"], store=store) == 0
    assert asyncio.run(store.list_catalog()) == []              # dry run wrote nothing
    assert lc.main([_write(tmp_path, [GOOD])], store=store) == 0
    assert [e["id"] for e in asyncio.run(store.list_catalog())] == ["example-edge-a"]
    assert "Loaded 1" in capsys.readouterr().out


def test_no_uri_is_clean_error(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("MONGODB_URI", raising=False)
    (tmp_path / ".env.local").write_text("MONGODB_URI=mongodb://example.invalid/x"+chr(10))
    monkeypatch.chdir(tmp_path)  # an env file next to the command is never read
    assert lc.main([_write(tmp_path, [GOOD])]) == 2
    assert "MONGODB_URI" in capsys.readouterr().err
