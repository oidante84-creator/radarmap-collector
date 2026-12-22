"""Read-only cloud mode: load the GitHub-published snapshot into local SQLite.

With RADAR_CLOUD_URL set, an app does not need to run source ingestors, VPN or
OCR. It downloads one gzipped snapshot per minute and feeds the existing local
API/WebSocket unchanged, so all platforms keep working identically.
"""
from __future__ import annotations

import gzip
import json
import logging
from datetime import datetime, timezone

import httpx
from sqlalchemy import delete, insert

from .config import get_settings
from .crypto import CLOUD_KEY, decrypt_bytes
from .database import engine
from .events import event_bus
from .models import EventRow
from .schemas import Event

logger = logging.getLogger("app.cloud")

_INDEX: dict = {}


def cloud_index() -> dict:
    return dict(_INDEX)


def _write_events(events: list[Event]) -> None:
    rows = []
    for event in events:
        data = event.model_dump(mode="json")
        row = {}
        for column in EventRow.__table__.columns:
            name = column.name
            if name == "metadata_":
                row[name] = data.get("metadata") or {}
            elif name == "dedup_key":
                row[name] = "|".join(event.dedup_key)
            elif name in data:
                value = data[name]
                if name in ("timestamp", "created_at", "updated_at", "expires_at") and isinstance(value, str):
                    try:
                        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    except ValueError:
                        value = None
                row[name] = value
        rows.append(row)
    with engine.begin() as connection:
        connection.execute(delete(EventRow))
        if rows:
            connection.execute(insert(EventRow), rows)


async def sync_once() -> int:
    settings = get_settings()
    base = settings.cloud_url.rstrip("/")
    if not base:
        return 0
    global _INDEX
    async with httpx.AsyncClient(timeout=35, follow_redirects=True) as client:
        snapshot_response = await client.get(f"{base}/snapshot.json.enc")
        snapshot_response.raise_for_status()
        bundle = json.loads(gzip.decompress(decrypt_bytes(
            snapshot_response.content, CLOUD_KEY
        )).decode("utf-8"))
    payload = bundle.get("events") or []
    index = {
        "schema": 2,
        "generated_at": bundle.get("generated_at"),
        "events": len(payload),
        "sources": bundle.get("sources") or [],
    }
    events = []
    for item in payload:
        try:
            events.append(Event(**item))
        except Exception:
            continue
    _write_events(events)
    _INDEX = index
    await event_bus.publish_snapshot(events, processing=False, compact=True, force=True)
    logger.info("cloud snapshot: %d events (generated %s)",
                len(events), index.get("generated_at"))
    return len(events)
