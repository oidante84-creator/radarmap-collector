"""Refresh the GitHub-hosted htmlweb.ru/geo settlement bundle and retrain LLM.

Usage (in GitHub Actions, with HTMLWEB_GEO_KEY secret):
    backend/.venv/bin/python backend/tools/fetch_htmlweb_geo.py \
        --push-repo oidante84-creator/radarmap-collector --token "$PUBLIC_REPO_TOKEN"
"""
from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.nlp import htmlweb_geo  # noqa: E402
from app.nlp.gazetteer import phonetic_key  # noqa: E402


def llm_examples_from_bundle(bundle: dict, limit: int = 4000) -> list[dict]:
    """Generate labelled country/region examples from htmlweb.ru settlements."""
    labels = ["other", "air_raid_alert", "uav_sighting", "missile_threat"]
    out = []
    places = sorted(bundle.get("places") or [], key=lambda p: -int(p.get("level") or 0))
    for idx, place in enumerate(places[:limit]):
        name = place.get("name") or ""
        full = place.get("full_name") or ""
        if not name or len(name) < 4:
            continue
        country = place.get("country") or "UA"
        if country not in ("UA", "RU"):
            continue
        if idx % 3 == 0:
            text = f"Фиксация БПЛА · {full}, {name}"
        elif idx % 3 == 1:
            text = f"Опасность по БПЛА · {full}, {name}"
        else:
            text = f"💥 {name} - вибухи"
        info = 1 if "вибухи" in text and idx % 6 == 0 else 0
        out.append({
            "event_id": f"htmlweb-{place.get('id') or idx}",
            "text": text,
            "informational": info,
            "cancellation": 0,
            "kind": labels.index("other" if info else (
                "uav_sighting" if "Фиксация" in text else "air_raid_alert")),
            "country": ["UA", "RU"].index(country),
        })
    return out


def api(method: str, path: str, token: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        "https://api.github.com" + path, data=data, method=method,
        headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "Content-Type": "application/json", "User-Agent": "RadarMap-Geo",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def push_file(repo: str, token: str, remote: str, content: bytes, message: str) -> None:
    blob = api("POST", f"/repos/{repo}/git/blobs", token, {
        "content": base64.b64encode(content).decode(), "encoding": "base64",
    })
    ref = api("GET", f"/repos/{repo}/git/ref/heads/main", token)["object"]["sha"]
    tree = api("POST", f"/repos/{repo}/git/trees", token, {
        "base_tree": ref,
        "tree": [{"path": remote, "mode": "100644", "type": "blob", "sha": blob["sha"]}],
    })
    commit = api("POST", f"/repos/{repo}/git/commits", token, {
        "message": message, "tree": tree["sha"], "parents": [ref],
    })
    api("PATCH", f"/repos/{repo}/git/refs/heads/main", token, {"sha": commit["sha"]})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", default="", help="htmlweb.ru API key (or HTMLWEB_GEO_KEY env)")
    ap.add_argument("--countries", nargs="+", default=["ua", "ru"])
    ap.add_argument("--out", default=str(ROOT / "backend/app/data/htmlweb_geo.json.gz"))
    ap.add_argument("--llm-corpus", default=str(ROOT / "backend/tools/htmlweb_llm_corpus.jsonl"))
    ap.add_argument("--push-repo", default="")
    ap.add_argument("--token", default="")
    args = ap.parse_args()

    key = args.key or __import__("os").environ.get("HTMLWEB_GEO_KEY", "")
    if not key:
        print("HTMLWEB_GEO_KEY not set; skipping live download (offline bundle preserved)")
        return 0
    bundle = htmlweb_geo.download_countries(tuple(args.countries), key=key)
    if len(bundle.get("places") or []) < 100:
        print("too few places downloaded; keeping existing bundle")
        return 0
    path = htmlweb_geo.write_bundle(bundle, Path(args.out))
    print("wrote", path, path.stat().st_size, "bytes; places:", len(bundle["places"]))

    examples = llm_examples_from_bundle(bundle)
    corpus = Path(args.llm_corpus)
    corpus.parent.mkdir(parents=True, exist_ok=True)
    with corpus.open("w", encoding="utf-8") as stream:
        for item in examples:
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")
    print("LLM training examples from htmlweb.ru:", len(examples))

    if args.push_repo and args.token:
        push_file(args.push_repo, args.token, "backend/app/data/htmlweb_geo.json.gz",
                  path.read_bytes(), "Refresh htmlweb.ru/geo settlement bundle")
        push_file(args.push_repo, args.token, "backend/app/nlp/htmlweb_geo.py",
                  (ROOT / "backend/app/nlp/htmlweb_geo.py").read_bytes(),
                  "Update htmlweb.ru/geo helper")
        print("pushed bundle and helper to", args.push_repo)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
