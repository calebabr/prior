"""Owner loader for the strategy catalog.

    python -m control_api.tools.load_catalog <path.json> [--dry-run]

The file is a JSON list of catalog entries (or {"entries": [...]}). Each entry is validated by
`schemas.normalize_catalog_entry`; `--dry-run` validates only and touches no store. Without it the whole catalog
is replaced atomically in the configured store (MONGODB_URI / MONGODB_DB from the environment, else `.env.local`
at the repo root) and the count is printed. The real entries stay in a private file; this repo ships only
stand-in examples. Never prints the connection string.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from control_api.db import schemas as S

REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_ENTRIES = 50


def _env_local(path: Path) -> dict:
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def load_entries(path: Path) -> list[dict]:
    """Read and validate the file; raises ValueError with a plain message."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ValueError(f"cannot read {path.name}: {e.strerror or 'error'}") from e
    except ValueError as e:
        raise ValueError(f"{path.name} is not valid JSON") from e
    if isinstance(raw, dict):
        raw = raw.get("entries")
    if not isinstance(raw, list):
        raise ValueError("expected a JSON list of entries (or {\"entries\": [...]})")
    if len(raw) > MAX_ENTRIES:
        raise ValueError(f"too many entries ({len(raw)}, max {MAX_ENTRIES})")
    out: list[dict] = []
    seen: set[str] = set()
    for i, e in enumerate(raw):
        try:
            n = S.normalize_catalog_entry(e)
        except ValueError as ex:
            raise ValueError(f"entry {i}: {ex}") from ex
        if n["id"] in seen:
            raise ValueError(f"entry {i}: duplicate id {n['id']!r}")
        seen.add(n["id"])
        out.append(n)
    return out


async def _replace(entries: list[dict]) -> int:
    env = _env_local(REPO_ROOT / ".env.local")
    uri = os.environ.get("MONGODB_URI") or env.get("MONGODB_URI")
    if not uri:
        raise ValueError("MONGODB_URI is not set (environment or .env.local)")
    from control_api.db import get_store
    db = os.environ.get("MONGODB_DB") or env.get("MONGODB_DB")
    store = get_store(SimpleNamespace(store="mongo", mongodb_uri=uri, mongodb_db=db))
    try:
        return await store.replace_catalog(entries)
    finally:
        await store.close()


def main(argv: list[str] | None = None, store=None) -> int:
    p = argparse.ArgumentParser(description="Validate and load the strategy catalog into the store.")
    p.add_argument("path")
    p.add_argument("--dry-run", action="store_true", help="validate only; write nothing")
    a = p.parse_args(argv)
    try:
        entries = load_entries(Path(a.path))
        if a.dry_run:
            print(f"OK: {len(entries)} entries valid (dry run, nothing written)")
            return 0
        n = asyncio.run(store.replace_catalog(entries)) if store is not None else asyncio.run(_replace(entries))
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"Loaded {n} catalog entries")
    return 0


if __name__ == "__main__":
    sys.exit(main())
