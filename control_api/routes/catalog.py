"""GET /api/catalog: read-only strategy catalog (placeholders for future strategies plus the live ones).
Same auth as GET /api/strategies. Never writes anything and touches no trading, config or Stop path."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request

from ..auth.deps import current_user
from ..services import catalog as cat

router = APIRouter(prefix="/api")
STORE_TIMEOUT_S = 8.0


@router.get("/catalog")
async def get_catalog(request: Request, user: dict = Depends(current_user)) -> dict:
    try:
        return await asyncio.wait_for(cat.compose(request.app.state.store), STORE_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, "store_unavailable") from e
