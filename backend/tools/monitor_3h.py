"""Three-hour live monitoring of sources, parsing, LLM, map designations and GitHub DB.

Polls the encrypted cloud snapshot (GitHub Actions collector publishes every
~20 s), checks source health, geocoding/route/БЭК/cancellation invariants,
collects newly labelled messages and periodically retrains the tiny LLM model.

Usage:
    backend/.venv/bin/python backend/tools/monitor_3h.py --duration 10800
"""
from __future__ import annotations

import argparse
import base64
import gzip
import json
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

from app.crypto import decrypt_bytes  # noqa: E402
from app.nlp.features import features  # noqa: E402
from app.nlp import classifier  # noqa: E402
from app.normalization import haversine_km  # noqa: E402

import os

READ_TOKEN = os.environ.get("GITHUB_READ_TOKEN", "")
API = "https://api.github.com/repos/oidante84-creator/radarmap-data"
TMP = Path("/home/dante-01/tmp/opencode")
LOG = ROOT / "monitoring_3h.log"
CORPUS = TMP / "monitor_3h_corpus.jsonl"
REPORT = TMP / "monitor_3h_report.json"


def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat()} {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")


SNAPSHOT_URL = (
    "https://raw.githubusercontent.com/oidante84-creator/radarmap-data/"
    "gh-pages/data/snapshot.json.enc"
)


def fetch_snapshot(client: httpx.Client) -> tuple[str, dict]:
    """Fetch the freshest encrypted snapshot (Contents API, fallback raw CDN)."""
    import hashlib
    import time as _time
    headers = {"Cache-Control": "no-cache"}
    if READ_TOKEN:
        headers["Authorization"] = f"Bearer {READ_TOKEN}"
    raw = None
    try:
        r = client.get(
            f"{API}/contents/data/snapshot.json.enc?ref=gh-pages&t={int(_time.time())}",
            headers=headers, timeout=30,
        )
        r.raise_for_status()
        raw = base64.b64decode(r.json()["content"])
    except Exception as exc:
        log(f"Contents API fallback to raw: {exc}")
        r = client.get(f"{SNAPSHOT_URL}?t={int(_time.time())}",
                       headers={"Cache-Control": "no-cache"}, timeout=60)
        r.raise_for_status()
        raw = r.content
    sha = hashlib.sha256(raw).hexdigest()[:10]
    plain = decrypt_bytes(raw)
    if plain[:2] == b"\x1f\x8b":
        plain = gzip.decompress(plain)
    return sha, json.loads(plain)


def check_events(events: list[dict]) -> list[dict]:
    """Return detected anomalies for one snapshot."""
    issues: list[dict] = []
    for e in events:
        meta = e.get("metadata") or {}
        raw = e.get("raw_text") or ""
        lat, lon = e.get("lat"), e.get("lon")
        title = e.get("title") or ""
        # 1) БЭК must be on water (sea_point) and never carry land locations.
        if e.get("subtype") == "bek" or e.get("event_type") == "maritime":
            if not meta.get("sea_point"):
                issues.append({"type": "bek_no_sea_point", "title": title, "lat": lat, "lon": lon})
            if meta.get("locations"):
                issues.append({"type": "bek_land_locations", "title": title,
                               "count": len(meta["locations"])})
        # 2) Route lines should have realistic road geometry (>2 points).
        line = meta.get("route_line")
        if line and len(line.get("coords") or []) < 3:
            issues.append({"type": "route_straight_line", "title": title, "name": line.get("name")})
        # 3) Multiple locality markers must not be wildly scattered unless
        #    «и близлежащие» or direction targets justify it.
        locs = meta.get("locations") or []
        if (len(locs) > 1 and lat is not None and lon is not None
                and not any(k in raw.lower() for k in (
                    "близлежащ", "трасс", "дорог", "в направлении", "у напрямку",
                ))):
            far = [
                item.get("name") for item in locs
                if isinstance(item, dict)
                and isinstance(item.get("lat"), (int, float))
                and haversine_km(lat, lon, item["lat"], item["lon"]) > 120
            ]
            if far and "близлежащ" not in raw.lower():
                issues.append({"type": "far_duplicate_locations", "title": title, "names": far})
        # 4) Exact named locality accuracy: the main icon must sit on the
        #    settlement named in the message, not on a nearby village/reserve.
        if meta.get("no_map") or meta.get("informational"):
            continue
        if lat == 44.95 and lon == 34.1 and ("Керчь" in raw or "Черноморское" in raw):
            issues.append({"type": "crimea_centre_override", "title": title})
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and (
            "—" in raw or " - " in raw or "," in raw
        ):
            from app.normalization import _exact_locality
            from app.schemas import Country
            country = Country(e.get("country") or "RU")
            exact = _exact_locality(raw, e.get("region") or "", country)
            if exact is not None:
                dist = haversine_km(lat, lon, exact.lat, exact.lon)
                if dist > 15 and not meta.get("direction_report") and not meta.get("route_line"):
                    issues.append({
                        "type": "locality_mismatch", "title": title,
                        "expected": exact.name, "expected_lat": exact.lat,
                        "expected_lon": exact.lon, "actual_lat": lat,
                        "actual_lon": lon, "distance_km": round(dist, 1),
                        "raw": raw[:140],
                    })
    return issues


def label_new_messages(events: list[dict]) -> int:
    """Append newly seen unique messages labelled by the deterministic parser."""
    seen = set()
    if CORPUS.is_file():
        for line in CORPUS.read_text(encoding="utf-8").splitlines():
            try:
                seen.add(json.loads(line)["text"])
            except Exception:
                pass
    from app.nlp.extractor import extract_event
    from app.normalization import normalize
    added = 0
    with CORPUS.open("a", encoding="utf-8") as stream:
        for e in events:
            text = (e.get("raw_text") or "").strip()
            if len(text) < 8 or text in seen:
                continue
            seen.add(text)
            try:
                raw = extract_event(
                    text, source=e.get("source") or "monitor",
                    timestamp=datetime.now(timezone.utc),
                )
                if raw is None:
                    continue
                ev = normalize(raw)
                meta = ev.metadata or {}
                lowered = text.lower()
                cancel = int(bool(meta.get("cancellation")) or any(
                    phrase in lowered for phrase in (
                        "отбой", "відбій", "скасовано", "снят", "все чисто",
                        "всё чисто", "разрешено движение",
                    )
                ))
                info = int(bool(meta.get("informational") or meta.get("feed_only")) or cancel)
                kind = "other" if cancel else {
                    "air_raid_alert": "air_raid_alert",
                    "uav_sighting": "uav_sighting",
                    "missile_threat": "missile_threat",
                }.get(ev.event_type.value, "other")
                country = ev.country.value if ev.country.value in ("UA", "RU") else "UA"
                item = {
                    "event_id": "monitor-" + str(abs(hash(text)) % (10 ** 10)),
                    "text": text,
                    "informational": info,
                    "cancellation": cancel,
                    "kind": ["other", "air_raid_alert", "uav_sighting", "missile_threat"].index(kind),
                    "country": ["UA", "RU"].index(country),
                }
                stream.write(json.dumps(item, ensure_ascii=False) + "\n")
                added += 1
            except Exception as exc:
                log(f"label error: {exc}")
    return added


def retrain_model() -> None:
    out = BACKEND / "app" / "nlp" / "data" / "nlp_model.json"
    cmd = [
        sys.executable, str(BACKEND / "tools" / "train_nlp_model.py"),
        "--no-db",
        "--out", str(out),
    ]
    if CORPUS.is_file():
        cmd += ["--extra-corpus", str(CORPUS)]
    result = subprocess.run(cmd, capture_output=True, text=True, cwd=str(BACKEND))
    if result.returncode != 0:
        log("retrain FAILED: " + result.stdout[-300:] + result.stderr[-300:])
        return
    log(f"LLM retrained with monitoring corpus ({out.stat().st_size // 1024} KB)")
    # Sync model to local platform bundles.
    targets = [
        ROOT / "android/app/src/main/python/radarmap_backend/nlp/data/nlp_model.json",
        ROOT / "windows/runtime/backend/app/nlp/data/nlp_model.json",
        ROOT / "windows/portable/RadarMap/runtime/backend/app/nlp/data/nlp_model.json",
    ]
    for target in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(out.read_bytes())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=int, default=10800, help="seconds (3 h = 10800)")
    ap.add_argument("--interval", type=int, default=25)
    ap.add_argument("--retrain-every", type=int, default=1800)
    args = ap.parse_args()

    if not READ_TOKEN:
        raise SystemExit("set GITHUB_READ_TOKEN in the environment")
    TMP.mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + args.duration
    last_sha = ""
    last_retrain = time.monotonic()
    stats = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "duration_seconds": args.duration,
        "snapshots": 0, "commits": 0, "events": 0,
        "llm_available": classifier.available(),
        "sources": {}, "issues": Counter(), "issue_samples": [],
        "llm_predictions": 0,
    }
    log(f"monitoring started for {args.duration}s; LLM available={stats['llm_available']}")

    with httpx.Client(timeout=30) as client:
        while time.monotonic() < end:
            try:
                sha, data = fetch_snapshot(client)
                if sha != last_sha:
                    last_sha = sha
                    stats["commits"] += 1
                    events = data.get("events") or []
                    stats["snapshots"] += 1
                    stats["events"] = len(events)
                    sources = data.get("sources") or []
                    for src in sources:
                        stats["sources"][src.get("name") or "?"] = bool(src.get("healthy"))
                    issues = check_events(events)
                    for issue in issues:
                        stats["issues"][issue["type"]] += 1
                        if len(stats["issue_samples"]) < 60:
                            stats["issue_samples"].append(issue)
                    added = label_new_messages(events)
                    if stats["snapshots"] % 10 == 1 or issues:
                        healthy = sum(1 for v in stats["sources"].values() if v)
                        log(
                            f"snapshot {stats['snapshots']} commit={sha[:8]} "
                            f"events={len(events)} sources={healthy}/{len(stats['sources'])} "
                            f"new_labelled={added} issues={dict(stats['issues'])}"
                        )
                    # Exercise the tiny LLM on a few fresh messages.
                    if classifier.available():
                        for e in events[-5:]:
                            features((e.get("raw_text") or ""))
                            stats["llm_predictions"] += 1
                if time.monotonic() - last_retrain >= args.retrain_every:
                    log("periodic LLM retrain on accumulated labelled messages")
                    retrain_model()
                    last_retrain = time.monotonic()
            except Exception as exc:
                log(f"poll error: {exc}")
            time.sleep(args.interval)

    stats["finished_at"] = datetime.now(timezone.utc).isoformat()
    stats["issues"] = dict(stats["issues"])
    REPORT.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    log("monitoring finished; report: " + str(REPORT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
