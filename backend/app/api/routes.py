"""REST + SSE endpoints."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import SessionLocal, get_db
from ..events import event_bus, make_snapshot
from ..version import APP_VERSION, APP_BUILD
from ..cloud import cloud_index, cloud_status
from ..nlp.classifier import model_info
from ..nlp.templates import stats as template_stats
from ..nlp.ocr import stats as ocr_stats
from ..vpnctl import stats as vpn_stats
from ..ingestors.http import poll_count
from ..processing import processing_state
from ..normalization import to_utc
from ..repository import EventRepository
from ..schemas import Country, EventFilters, EventSubtype, EventType
from ..timeutil import serialize

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(prefix="/api", tags=["events"])


@router.get("/events")
def list_events(
    event_type: EventType | None = None,
    subtype: EventSubtype | None = None,
    country: Country | None = None,
    region: str | None = None,
    since: str | None = None,
    limit: int = Query(500, ge=1, le=5000),
    db: Session = Depends(get_db),
):
    parsed_since = None
    if since:
        try:
            parsed_since = to_utc(datetime.fromisoformat(since.replace("Z", "+00:00")))
        except ValueError:
            raise HTTPException(status_code=422, detail="invalid 'since' timestamp")

    filters = EventFilters(
        event_type=event_type,
        subtype=subtype,
        country=country,
        region=region,
        since=parsed_since,
        limit=limit,
        include_feed=True,
    )
    events = EventRepository(db).list(filters)
    return [serialize(event) for event in events]


@router.get("/events/{event_id}")
def get_event(event_id: str, db: Session = Depends(get_db)):
    event = EventRepository(db).get(event_id)
    if not event:
        raise HTTPException(status_code=404, detail="event not found")
    return serialize(event)


@router.get("/geojson")
def geojson(db: Session = Depends(get_db)):
    events = EventRepository(db).all_recent(24)
    return {
        "type": "FeatureCollection",
        "features": [e.to_geojson_feature() for e in events],
    }


@router.get("/history")
def history(limit: int = Query(100, ge=1, le=500), db: Session = Depends(get_db)):
    """Archived cancelled/faded events with the full message series (`metadata.history`)."""
    return [serialize(event) for event in EventRepository(db).list_inactive(limit)]


@router.get("/stats")
def stats(db: Session = Depends(get_db)):
    return EventRepository(db).stats().model_dump()


@router.get("/status")
def status():
    return processing_state.to_dict()


@router.get("/sources")
def sources(request: Request):
    manager = getattr(request.app.state, "manager", None)
    return manager.sources_info() if manager else []


@router.post("/shutdown")
async def shutdown(request: Request):
    """Stop all local app processes. GitHub Actions collector stays untouched."""
    host = request.client.host if request.client else ""
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise HTTPException(status_code=403, detail="local only")
    try:
        from ..vpnctl import stop as stop_vpn
        stop_vpn()
    except Exception:
        pass
    flag = os.environ.get("RADAR_STOP_FILE")
    if flag:
        try:
            Path(flag).write_text("1", encoding="utf-8")
        except OSError:
            pass
    # Return the HTTP response before terminating the local server.
    asyncio.get_running_loop().call_later(0.3, lambda: os.kill(os.getpid(), signal.SIGTERM))
    return {"ok": True, "github_continues": True}


@router.get("/config")
def config():
    return {
        "app_name": settings.app_name,
        "version": APP_VERSION,
        "build": APP_BUILD,
        "disclaimer": "Неофициальная карта. Данные из открытых источников могут быть неточными и опаздывать. Не используйте для принятия решений.",
        "data_mode": "real",
        "realtime_transport": "websocket",
        "timezone": "Europe/Moscow",
        "max_active_age_hours": settings.max_active_age_hours,
        "nlp_model": model_info(),
        "nlp_templates": template_stats(),
        "cloud_mode": bool(get_settings().cloud_url),
        "cloud_url": get_settings().cloud_url,
        "cloud_updated_at": (cloud_index().get("generated_at")
                             or cloud_status().get("last_sync")),
        "cloud_last_sync": cloud_status().get("last_sync"),
        "cloud_error": cloud_status().get("last_error"),
        "nlp_model_decisions": os.environ.get("NLP_MODEL_DECISIONS", "false").lower() == "true",
    }


@router.get("/stream")
async def stream(request: Request) -> StreamingResponse:
    """Server-Sent Events fallback for clients behind proxies that block WebSockets."""

    async def generator():
        subscription = await event_bus.open_subscription()
        try:
            yield ": connected\n\n"
            with SessionLocal() as db:
                since = datetime.now(timezone.utc) - timedelta(hours=24)
                recent = EventRepository(db).list(
                    EventFilters(since=since, limit=5000, include_feed=True)
                )
            snapshot = make_snapshot(
                recent, processing=processing_state.to_dict()["processing"], compact=True
            )
            yield f"data: {json.dumps(snapshot, ensure_ascii=False)}\n\n"

            while True:
                if await request.is_disconnected():
                    break
                message = await subscription.receive(timeout=15)
                if message is None:
                    yield ": keepalive\n\n"
                else:
                    yield f"data: {json.dumps(message, ensure_ascii=False)}\n\n"
        except Exception as exc:
            logger.warning("SSE stream closed: %s", exc)
        finally:
            subscription.close()

    return StreamingResponse(generator(), media_type="text/event-stream")


@router.get("/metrics")
def metrics():
    """Lightweight runtime metrics for CPU/RAM/IO tuning."""
    try:
        stat = open("/proc/self/stat").read().rsplit(")", 1)[1].split()
        ticks = (int(stat[11]) + int(stat[12])) / os.sysconf("SC_CLK_TCK")
        uptime = float(open("/proc/uptime").read().split()[0])
        cpu_percent = round(100 * ticks / max(1.0, uptime), 1)
    except Exception:
        cpu_percent = 0.0
    rss_kb = 0
    try:
        for line in open("/proc/self/status"):
            if line.startswith("VmRSS:"):
                rss_kb = int(line.split()[1])
                break
    except Exception:
        pass
    return {
        "process": {"cpu_percent": cpu_percent, "rss_mb": round(rss_kb / 1024, 1)},
        "snapshot_bytes": getattr(event_bus, "_last_snapshot_bytes", 0),
        "polls": poll_count(),
        "ocr": ocr_stats(),
        "vpn": vpn_stats(),
        "nlp_templates": template_stats(),
    }
