"""Read-only API for archived native events."""
from __future__ import annotations

from fastapi import APIRouter, Query

from . import native_event_log
from .config import envelope

router = APIRouter(prefix="/api/v1")


@router.get("/sessions/{session_id}/native-events")
async def list_native_events(
    session_id: str,
    after_id: int = Query(0),
    limit: int = Query(100),
):
    items = native_event_log.query(session_id, after_id=after_id, limit=limit)
    return envelope({
        "items": items,
        "nextAfterId": items[-1]["id"] if items else after_id,
    }, code=0, msg="")
