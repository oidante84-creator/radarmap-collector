"""WebSocket endpoint for pushing live events."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..database import SessionLocal
from ..events import event_bus, make_snapshot
from ..processing import processing_state
from ..repository import EventRepository
from ..schemas import EventFilters
from ..timeutil import serialize

logger = logging.getLogger(__name__)
router = APIRouter(tags=["realtime"])


async def _watch_disconnect(websocket: WebSocket) -> None:
    """Block until the client closes (or sends anything), so we can stop promptly."""
    while True:
        await websocket.receive_text()


@router.websocket("/ws/events")
async def ws_events(websocket: WebSocket) -> None:
    await websocket.accept()
    # Subscribe BEFORE sending the snapshot so no live event is lost in between.
    subscription = await event_bus.open_subscription()
    client_task = asyncio.create_task(_watch_disconnect(websocket))
    bus_task: asyncio.Task | None = None

    try:
        with SessionLocal() as db:
            from datetime import datetime, timedelta, timezone
            recent = EventRepository(db).list(
                EventFilters(
                    since=datetime.now(timezone.utc) - timedelta(hours=24),
                    limit=5000, include_inactive=True,
                )
            )
        await websocket.send_json(make_snapshot(
            recent, processing=processing_state.to_dict()["processing"], compact=True
        ))

        while True:
            bus_task = asyncio.create_task(subscription.receive())
            done, _ = await asyncio.wait(
                {bus_task, client_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if client_task in done:
                break
            message = bus_task.result()
            if message is not None:
                await websocket.send_json(message)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning("websocket closed: %s", exc)
    finally:
        for task in (client_task, bus_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (client_task, bus_task) if t is not None),
            return_exceptions=True,
        )
        subscription.close()
