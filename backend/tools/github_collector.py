"""GitHub Actions collector: parse sources and publish a compact encrypted snapshot.

Usage:
    python tools/github_collector.py --data-dir site/data --pub-dir pub --loop

Keeps one IngestorManager and one SQLite database alive across publish cycles, so
new source reports reach the public encrypted bundle within ~20-40 seconds with
no repeated bootstrap and no loss of the 24-hour history.

Publishes only public event data (no VPN configs, no keys, no secrets):
    pub/data/snapshot.json.enc  — last 24h events in the same shape as /api/events
    pub/data/history.json.enc   — raw source messages for offline model training
    pub/data/manifest.json      — generation time and ciphertext sizes
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import gzip
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import logging  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402
from encrypt_publish import encrypt_bundle  # noqa: E402
from app.cloud import _write_events  # noqa: E402
from app.crypto import CLOUD_KEY, decrypt_bytes  # noqa: E402
from app.database import SessionLocal, init_db  # noqa: E402
from app.ingestors.manager import IngestorManager  # noqa: E402
from app.models import EventMessageRow  # noqa: E402
from app.processing import processing_state  # noqa: E402
from app.repository import EventRepository  # noqa: E402
from app.schemas import Event, EventFilters  # noqa: E402
from app.timeutil import serialize  # noqa: E402

DATA_REPO = "oidante84-creator/radarmap-data"
_DB_INIT = False


def prepare_db() -> None:
    global _DB_INIT
    if not _DB_INIT:
        init_db()
        _DB_INIT = True


def load_previous(data_dir: Path) -> int:
    path = data_dir / "snapshot.json.gz"
    if not path.exists():
        return 0
    try:
        payload = json.loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
        events = []
        for item in payload:
            try:
                event = Event(**item)
            except Exception:
                continue
            # State markers are synthesized from state_rows on every read;
            # never persist them into the events table or they duplicate.
            if event.id.startswith("state-") or (event.metadata or {}).get("map_state"):
                continue
            if not event.is_relevant():
                continue
            events.append(event)
        _write_events(events)
        return len(events)
    except Exception as exc:
        print("previous snapshot load failed:", exc, flush=True)
        return 0


def restore_from_github(data_dir: Path, key: str, token: str) -> int:
    """Inherit the last published 24h state when starting on a fresh runner."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    urls = [
        f"https://api.github.com/repos/{DATA_REPO}/contents/data/snapshot.json.enc",
        f"https://github.com/{DATA_REPO}/raw/refs/heads/gh-pages/data/snapshot.json.enc",
    ]
    for url in urls:
        try:
            req_headers = headers if "api.github.com" in url else {}
            params = {"ref": "gh-pages"} if "api.github.com" in url else None
            with httpx.Client(timeout=35, follow_redirects=True, headers=req_headers) as client:
                response = client.get(url, params=params)
                response.raise_for_status()
                raw = (base64.b64decode(response.json()["content"])
                       if "api.github.com" in url else response.content)
            bundle = json.loads(gzip.decompress(decrypt_bytes(raw, key)).decode("utf-8"))
            payload = bundle.get("events") or []
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "snapshot.json.gz").write_bytes(gzip.compress(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                compresslevel=6,
            ))
            return load_previous(data_dir)
        except Exception as exc:
            print("github state restore failed:", url.split("/")[2], exc, flush=True)
    return 0


def read_state() -> tuple[list, list]:
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        events = EventRepository(db).list(
            EventFilters(since=now - timedelta(hours=24), limit=5000, include_feed=True)
        )
        messages = list(db.scalars(
            select(EventMessageRow).where(
                EventMessageRow.timestamp >= now - timedelta(hours=24)
            )
        ))
    return events, messages


def write_plain(data_dir: Path, events: list, messages: list, manager: IngestorManager) -> dict:
    # The snapshot must contain each event/state id exactly once, with the
    # freshest state winning.
    unique = {}
    for event in events:
        current = unique.get(event.id)
        if current is None or event.timestamp >= current.timestamp:
            unique[event.id] = event
    events = list(unique.values())
    # Precompute all icon/shading/route instructions on the GitHub collector so
    # end devices just draw the ready-made snapshot.
    from app.display import display_of
    payload = []
    for event in events:
        item = serialize(event, compact=True)
        meta = dict(item.get("metadata") or {})
        meta["display"] = display_of(event)
        item["metadata"] = meta
        payload.append(item)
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
    return index


def init_pub_repo(pub_dir: Path) -> None:
    pub_dir.mkdir(parents=True, exist_ok=True)
    (pub_dir / "index.html").write_text("Radar Map encrypted data\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "gh-pages"], cwd=pub_dir, check=True)
    subprocess.run(["git", "config", "user.email", "radarmap-bot@users.noreply.github.com"],
                   cwd=pub_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Radar Map Bot"],
                   cwd=pub_dir, check=True)


def git_push(pub_dir: Path, repo: str, token: str, message: str) -> None:
    subprocess.run(["git", "add", "-A"], cwd=pub_dir, check=True)
    commit = subprocess.run(
        ["git", "commit", "-q", "-m", message], cwd=pub_dir,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"https://{token}@github.com/{repo}.git" if token else f"https://github.com/{repo}.git"
    subprocess.run(
        ["git", "-c", "http.https://github.com/.extraheader=",
         "push", "-q", "-f", url, "HEAD:gh-pages"],
        cwd=pub_dir, check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if commit.returncode:
        print("empty commit pushed to refresh timestamp", flush=True)


def publish_cycle(data_dir: Path, pub_dir: Path, manager: IngestorManager,
                  repo: str, token: str, key: str) -> dict:
    events, messages = read_state()
    index = write_plain(data_dir, events, messages, manager)
    manifest = encrypt_bundle(data_dir, pub_dir / "data", key)
    git_push(pub_dir, repo, token, f"Encrypted snapshot {index['generated_at']}")
    print("published:", json.dumps({k: v for k, v in index.items() if k != "sources"},
                                   ensure_ascii=False), flush=True)
    print("encrypted:", json.dumps(manifest), flush=True)
    return index


async def run_loop(data_dir: Path, pub_dir: Path, manager: IngestorManager,
                   publish_every: int, repo: str, token: str, key: str) -> None:
    prepare_db()
    restored = load_previous(data_dir)
    if not restored:
        restored = restore_from_github(data_dir, key, token)
    print("restored previous events:", restored, flush=True)
    for ingestor in manager.ingestors:
        loader = getattr(ingestor, "load_state_cache", None)
        if loader:
            loader(data_dir / "rm_state.json")
    init_pub_repo(pub_dir)
    await manager.start()
    try:
        wait_until = time.monotonic() + 90
        while processing_state.bootstrapping and time.monotonic() < wait_until:
            await asyncio.sleep(1)
        print("bootstrap complete:", not processing_state.bootstrapping, flush=True)
        iteration = 0
        while True:
            started = time.monotonic()
            try:
                publish_cycle(data_dir, pub_dir, manager, repo, token, key)
                iteration += 1
                print(f"iteration {iteration} done at {datetime.now(timezone.utc):%H:%M:%S}",
                      flush=True)
            except Exception as exc:
                # One failed cycle must never kill the long-running collector.
                print("publish cycle failed:", repr(exc), flush=True)
            elapsed = time.monotonic() - started
            if elapsed < publish_every:
                await asyncio.sleep(publish_every - elapsed)
    finally:
        await manager.stop()


def publish(data_dir: Path, manager: IngestorManager, wait_seconds: int) -> None:
    """Single-shot mode kept for local diagnostics."""
    prepare_db()
    restored = load_previous(data_dir)
    print("restored previous events:", restored, flush=True)

    async def collect():
        await manager.start()
        end = time.monotonic() + wait_seconds
        while processing_state.bootstrapping and time.monotonic() < end:
            await asyncio.sleep(1)
        print("bootstrap complete:", not processing_state.bootstrapping, flush=True)
        events, messages = read_state()
        await manager.stop()
        return events, messages

    events, messages = asyncio.run(collect())
    index = write_plain(data_dir, events, messages, manager)
    print("published:", json.dumps({k: v for k, v in index.items() if k != "sources"}),
          flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="site/data")
    parser.add_argument("--pub-dir", default="pub")
    parser.add_argument("--wait-seconds", type=int, default=180)
    parser.add_argument("--publish-every", type=int, default=20)
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--repo", default=os.environ.get("PUBLIC_REPO", DATA_REPO))
    parser.add_argument("--token", default=os.environ.get("PUBLIC_REPO_TOKEN", ""))
    parser.add_argument("--key", default=os.environ.get("RADAR_DATA_KEY") or CLOUD_KEY)
    args = parser.parse_args()

    manager = IngestorManager()
    if args.loop:
        asyncio.run(run_loop(
            Path(args.data_dir), Path(args.pub_dir), manager,
            args.publish_every, args.repo, args.token, args.key,
        ))
    else:
        publish(Path(args.data_dir), manager, args.wait_seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
