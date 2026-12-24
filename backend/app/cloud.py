"""Read-only cloud mode: load the GitHub-published snapshot into local SQLite.

With RADAR_CLOUD_URL set, an app does not need to run source ingestors, VPN or
OCR. It checks a ~100-byte manifest every 10 seconds and downloads/decrypts the
snapshot only when the GitHub bundle actually changed, feeding the existing local
API/WebSocket unchanged so all platforms keep working identically.
"""
from __future__ import annotations

import base64
import gc
import gzip
import json
import os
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
_LAST_SYNC: str | None = None
_LAST_ERROR: str | None = None

_RAW_BASE = "https://github.com/oidante84-creator/radarmap-data/raw/refs/heads/gh-pages/data"
_PAGES_BASE = "https://oidante84-creator.github.io/radarmap-data/data"


def cloud_index() -> dict:
    return dict(_INDEX)


def cloud_status() -> dict:
    return {"last_sync": _LAST_SYNC, "last_error": _LAST_ERROR}


def cloud_failed(message: str) -> None:
    global _LAST_ERROR
    _LAST_ERROR = str(message)[:200]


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
    # GitHub bundle can contain duplicate state ids; keep the freshest copy.
    unique = {}
    for row in rows:
        current = unique.get(row["id"])
        if current is None or (row.get("timestamp") or datetime.min.replace(tzinfo=timezone.utc)) >= (
            current.get("timestamp") or datetime.min.replace(tzinfo=timezone.utc)
        ):
            unique[row["id"]] = row
    rows = list(unique.values())
    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA cache_size = -16000")
        connection.execute(delete(EventRow))
        if rows:
            connection.execute(insert(EventRow), rows)


def _api_url(base: str, filename: str) -> str | None:
    if "api.github.com" not in base or "/contents/" not in base:
        return None
    return ("https://api.github.com/repos/oidante84-creator/radarmap-data/contents/"
            + base.split("/contents/", 1)[-1].rstrip("/") + "/" + filename)


async def _fetch_json(client: httpx.AsyncClient, base: str, filename: str,
                      token: str) -> dict | None:
    api = _api_url(base, filename)
    candidates = [api] if api else []
    if "api.github.com" in base:
        candidates += [f"{_RAW_BASE}/{filename}", f"{_PAGES_BASE}/{filename}"]
    else:
        candidates = [f"{base.rstrip('/')}/{filename}"]
    for url in candidates:
        if not url:
            continue
        try:
            headers = {"Authorization": f"Bearer {token}"} if token and "api.github.com" in url else {}
            response = await client.get(url, params={"ref": "gh-pages"} if api and url == api else None,
                                        headers=headers)
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and "content" in payload:
                return json.loads(base64.b64decode(payload["content"]).decode("utf-8"))
            if isinstance(payload, dict):
                return payload
        except Exception:
            continue
    return None


async def _fetch_snapshot(client: httpx.AsyncClient, base: str, token: str) -> dict:
    api = _api_url(base, "snapshot.json.enc")
    candidates = [api] if api else []
    if "api.github.com" in base:
        candidates += [f"{_RAW_BASE}/snapshot.json.enc", f"{_PAGES_BASE}/snapshot.json.enc"]
    else:
        candidates = [f"{base.rstrip('/')}/snapshot.json.enc"]
    last_error = None
    for url in candidates:
        if not url:
            continue
        try:
            headers = {"Authorization": f"Bearer {token}"} if token and "api.github.com" in url else {}
            response = await client.get(url, params={"ref": "gh-pages"} if api and url == api else None,
                                        headers=headers)
            response.raise_for_status()
            data = response.json() if api and url == api else None
            raw_bytes = (base64.b64decode(data["content"])
                         if isinstance(data, dict) and "content" in data else response.content)
            return json.loads(gzip.decompress(decrypt_bytes(raw_bytes, CLOUD_KEY)).decode("utf-8"))
        except Exception as exc:
            last_error = exc
    raise last_error or RuntimeError("no cloud snapshot available")


async def sync_once() -> int:
    settings = get_settings()
    base = settings.cloud_url.rstrip("/")
    if not base:
        return 0
    global _INDEX, _LAST_SYNC, _LAST_ERROR
    token = os.environ.get("GITHUB_READ_TOKEN", "")
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        manifest = await _fetch_json(client, base, "manifest.json", token)
        updated_at = (manifest or {}).get("updated_at")
        if updated_at and _INDEX.get("generated_at") == updated_at and _INDEX.get("events"):
            _LAST_SYNC = datetime.now(timezone.utc).isoformat()
            _LAST_ERROR = None
            return int(_INDEX["events"])
        bundle = await _fetch_snapshot(client, base, token)

    payload = bundle.get("events") or []
    index = {
        "schema": 2,
        "generated_at": updated_at or bundle.get("generated_at"),
        "events": len(payload),
        "sources": bundle.get("sources") or [],
    }
    events = []
    for item in payload:
        try:
            event = Event(**item)
        except Exception:
            continue
        if event.is_relevant(include_feed=True):
            events.append(event)
    _write_events(events)
    _INDEX = index
    _LAST_SYNC = datetime.now(timezone.utc).isoformat()
    _LAST_ERROR = None
    await event_bus.publish_snapshot(events, processing=False, compact=True, force=True)
    gc.collect()
    logger.info("cloud snapshot: %d events (generated %s)",
                len(events), index.get("generated_at"))
    return len(events)
