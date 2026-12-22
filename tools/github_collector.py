"""GitHub Actions collector: parse sources and publish a compact cloud snapshot.

Usage:
    python tools/github_collector.py --data-dir site/data

Publishes only public event data (no VPN configs, no keys, no secrets):
    data/index.json         — generation time, counts, source health
    data/snapshot.json.gz   — last 24h events in the same shape as /api/events
    data/history.json.gz    — raw source messages for offline model training
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app.cloud import _write_events  # noqa: E402
from app.database import SessionLocal, engine, init_db  # noqa: E402
from app.ingestors.manager import IngestorManager  # noqa: E402
from app.models import EventMessageRow  # noqa: E402
from app.processing import processing_state  # noqa: E402
from app.repository import EventRepository  # noqa: E402
from app.schemas import Event, EventFilters  # noqa: E402
from app.timeutil import serialize  # noqa: E402


def load_previous(data_dir: Path) -> int:
    path = data_dir / "snapshot.json.gz"
    if not path.exists():
        return 0
    try:
        payload = json.loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
        events = []
        for item in payload:
            try:
                events.append(Event(**item))
            except Exception:
                continue
        _write_events(events)
        return len(events)
    except Exception as exc:
        print("previous snapshot load failed:", exc)
        return 0


def publish(data_dir: Path, manager: IngestorManager, wait_seconds: int) -> None:
    init_db()
    restored = load_previous(data_dir)
    print("restored previous events:", restored, flush=True)
    import asyncio

    async def collect():
        await manager.start()
        end = time.monotonic() + wait_seconds
        while processing_state.bootstrapping and time.monotonic() < end:
            await asyncio.sleep(1)
        print("bootstrap complete:", not processing_state.bootstrapping, flush=True)
        now = datetime.now(timezone.utc)
        with SessionLocal() as db:
            events = EventRepository(db).list(
                EventFilters(since=now - timedelta(hours=24), limit=5000,
                             include_inactive=True)
            )
            from sqlalchemy import select
            messages = list(db.scalars(
                select(EventMessageRow).where(
                    EventMessageRow.timestamp >= now - timedelta(hours=24)
                )
            ))
        await manager.stop()
        return events, messages

    events, messages = asyncio.run(collect())
    payload = [serialize(event, compact=True) for event in events]
    data_dir.mkdir(parents=True, exist_ok=True)
    compressed = gzip.compress(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        compresslevel=6,
    )
    (data_dir / "snapshot.json.gz").write_bytes(compressed)

    history = [{
        "timestamp": item.timestamp.isoformat(),
        "source": item.source,
        "region": item.region,
        "phase": item.phase,
        "raw_text": item.raw_text,
    } for item in messages]
    (data_dir / "history.json.gz").write_bytes(
        gzip.compress(json.dumps(history, ensure_ascii=False).encode("utf-8"), compresslevel=6)
    )
    index = {
        "schema": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "events": len(payload),
        "messages_24h": len(history),
        "snapshot_bytes": len(compressed),
        "sources": manager.sources_info(),
    }
    (data_dir / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print("published:", json.dumps({k: v for k, v in index.items() if k != "sources"}),
          flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="site/data")
    parser.add_argument("--wait-seconds", type=int, default=180)
    args = parser.parse_args()
    publish(Path(args.data_dir), IngestorManager(), args.wait_seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
