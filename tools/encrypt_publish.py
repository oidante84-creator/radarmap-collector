"""Prepare encrypted files for the public GitHub Pages repository.

Usage:
    python tools/encrypt_publish.py --data-dir site/data --out pub/data

Only ciphertext + a minimal non-sensitive manifest are written to --out.
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))
from app.crypto import CLOUD_KEY, encrypt_bytes  # noqa: E402


def encrypt_bundle(src: Path, dst: Path, key: str = CLOUD_KEY) -> dict:
    """Encrypt the plain snapshot/history into a self-contained public bundle."""
    dst.mkdir(parents=True, exist_ok=True)
    index = json.loads((src / "index.json").read_text(encoding="utf-8"))
    events = json.loads(gzip.decompress((src / "snapshot.json.gz").read_bytes()).decode("utf-8"))
    bundle = {
        "schema": 2,
        "generated_at": index.get("generated_at") or datetime.now(timezone.utc).isoformat(),
        "sources": index.get("sources") or [],
        "events": events,
    }
    snapshot_enc = encrypt_bytes(
        gzip.compress(
            json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            compresslevel=6,
        ),
        key,
    )
    (dst / "snapshot.json.enc").write_bytes(snapshot_enc)
    history_enc = encrypt_bytes((src / "history.json.gz").read_bytes(), key)
    (dst / "history.json.enc").write_bytes(history_enc)
    manifest = {
        "schema": 2,
        "updated_at": bundle["generated_at"],
        "snapshot_bytes": len(snapshot_enc),
        "history_bytes": len(history_enc),
    }
    (dst / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    (dst.parent / "index.html").write_text("Radar Map encrypted data\n", encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="site/data")
    parser.add_argument("--out", default="pub/data")
    parser.add_argument("--key", default=CLOUD_KEY)
    args = parser.parse_args()

    manifest = encrypt_bundle(Path(args.data_dir), Path(args.out), args.key or CLOUD_KEY)
    print("encrypted:", json.dumps(manifest), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
