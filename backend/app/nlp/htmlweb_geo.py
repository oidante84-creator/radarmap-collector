"""htmlweb.ru/geo helper: authoritative settlement/coordinate enrichment.

Runs in the GitHub collector (where network and API key are available) and
falls back to the bundled offline snapshot on end devices. The free API has a
daily per-IP quota; set HTMLWEB_GEO_KEY from your htmlweb.ru profile to unlock
bulk city lists, synonyms and unlimited lookups.

API docs: https://htmlweb.ru/geo/api_get_data.php
"""
from __future__ import annotations

import gzip
import json
import os
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

BASE = "https://htmlweb.ru"
_TIMEOUT = 6.0
_CACHE: dict[str, tuple[float, list["HtmlWebPlace"]]] = {}
_LOCAL: dict | None = None


@dataclass(frozen=True)
class HtmlWebPlace:
    name: str
    lat: float
    lon: float
    country: str = ""
    region: str = ""
    district: str = ""
    english: str = ""
    full_name: str = ""
    level: int = 0
    source: str = "htmlweb.ru"


def _api_key() -> str:
    return os.environ.get("HTMLWEB_GEO_KEY", "").strip()


def _get(path: str, key: str | None = None) -> dict:
    import httpx
    params: dict[str, str] = {}
    api_key = key if key is not None else _api_key()
    if api_key:
        params["api_key"] = api_key
    url = BASE + path
    if "?" in path:
        url += "&api_key=" + urllib.parse.quote(api_key) if api_key else ""
    r = httpx.get(url, params=params if "?" not in path else None, timeout=_TIMEOUT)
    r.raise_for_status()
    return r.json()


def search(name: str, country: str = "", key: str | None = None) -> list[HtmlWebPlace]:
    """Live name search via /json/geo/search."""
    name = (name or "").strip()
    if len(name) < 3:
        return []
    now = time.monotonic()
    cache_key = (name.lower(), country.lower())
    cached = _CACHE.get(cache_key)
    if cached and now - cached[0] < 3600:
        return cached[1]
    params = "search=" + urllib.parse.quote(name)
    if country:
        params += "&country=" + urllib.parse.quote(country)
    try:
        data = _get("/json/geo/search?" + params, key)
    except Exception:
        return []
    if data.get("limit", 1) <= 0 or data.get("error"):
        return []
    cities = data.get("city") or {}
    if isinstance(cities, dict):
        cities = list(cities.values())
    places: list[HtmlWebPlace] = []
    for item in cities:
        try:
            lat, lon = float(item["latitude"]), float(item["longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        places.append(HtmlWebPlace(
            name=str(item.get("name") or ""), lat=lat, lon=lon,
            country=str(item.get("country") or ""),
            region=str(item.get("full_name") or ""),
            district=str(item.get("rajon") or ""),
            english=str(item.get("english") or ""),
            full_name=str(item.get("full_name") or ""),
            level=int(item.get("level") or 0),
        ))
    _CACHE[cache_key] = (now, places)
    return places


def synonyms(name: str, key: str | None = None) -> list[str]:
    """Alternative spellings (UA/RU/Latin) via /json/geo/sinonim."""
    try:
        data = _get("/json/geo/sinonim?sinonim=" + urllib.parse.quote(name), key)
    except Exception:
        return []
    if data.get("limit", 1) <= 0:
        return []
    return [str(item.get("sinonim") or "") for item in (data.get("items") or [])]


def local_path() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "htmlweb_geo.json.gz"


def load_local() -> dict:
    """Load the GitHub-hosted offline htmlweb.ru settlement snapshot."""
    global _LOCAL
    if _LOCAL is not None:
        return _LOCAL
    path = local_path()
    result: dict = {"places": [], "by_key": {}, "synonyms": {}}
    if path.is_file():
        try:
            with gzip.open(path, "rt", encoding="utf-8") as stream:
                result = json.load(stream)
        except (OSError, ValueError):
            pass
    _LOCAL = result
    return _LOCAL


def lookup_local(name: str, country: str = "", region: str = "") -> HtmlWebPlace | None:
    """Resolve a settlement from the bundled GitHub data (no network/key)."""
    from .gazetteer import normalize_text, phonetic_key, same_region

    data = load_local()
    key = phonetic_key(name)
    candidates = data.get("by_key", {}).get(key) or []
    if not candidates:
        for place in data.get("places") or []:
            if phonetic_key(place["name"]) == key or phonetic_key(place.get("english") or "") == key:
                candidates.append(place)
    if not candidates:
        return None
    best, best_rank = None, None
    for item in candidates:
        if country and item.get("country") and item["country"].upper() != country.upper():
            continue
        in_region = bool(region and same_region(item.get("full_name") or "", region))
        rank = (0 if in_region else 1, -int(item.get("level") or 0), item.get("name", ""))
        if best_rank is None or rank < best_rank:
            best_rank, best = rank, item
    if best is None:
        return None
    return HtmlWebPlace(
        name=best["name"], lat=float(best["latitude"]), lon=float(best["longitude"]),
        country=best.get("country", ""), region=best.get("full_name", ""),
        english=best.get("english", ""), full_name=best.get("full_name", ""),
        level=int(best.get("level") or 0), source="htmlweb.ru-offline",
    )


def download_countries(
    countries: tuple[str, ...] = ("ua", "ru"),
    key: str = "",
    perpage: int = 500,
) -> dict:
    """Bulk-download city lists and build the compressed GitHub data bundle."""
    from .gazetteer import phonetic_key

    places: list[dict] = []
    seen: set[tuple] = set()
    for country in countries:
        page = 1
        while page <= 200:
            path = (
                "/json/geo/city_list?country=" + urllib.parse.quote(country)
                + f"&p={page}&perpage={perpage}"
            )
            try:
                data = _get(path, key)
            except Exception as exc:
                print("htmlweb city_list error:", country, page, exc, flush=True)
                break
            items = data.get("items") or []
            if not items:
                break
            for item in items:
                try:
                    lat, lon = float(item["latitude"]), float(item["longitude"])
                except (KeyError, TypeError, ValueError):
                    continue
                uid = (item.get("name"), round(lat, 3), round(lon, 3))
                if uid in seen:
                    continue
                seen.add(uid)
                places.append({
                    "id": item.get("id"), "name": item.get("name"),
                    "english": item.get("english", ""), "latitude": lat, "longitude": lon,
                    "country": item.get("country") or country.upper(),
                    "full_name": item.get("full_name", ""),
                    "level": int(item.get("level") or 0),
                })
            if len(items) < perpage:
                break
            page += 1
        print("htmlweb:", country, "total places:", len(places), flush=True)

    # Fetch alternative spellings for major cities to improve RU/UA/Latin lookup.
    synonyms_map: dict[str, list[str]] = {}
    for place in sorted(places, key=lambda x: -x.get("level", 0))[:120]:
        try:
            alt = synonyms(place["name"], key)
        except Exception:
            alt = []
        if alt:
            synonyms_map[place["name"]] = alt[:16]

    by_key: dict[str, list[dict]] = {}
    for place in places:
        for alias in {place["name"], place.get("english", "")} | set(synonyms_map.get(place["name"], [])):
            if not alias:
                continue
            k = phonetic_key(alias)
            if len(k) >= 3:
                by_key.setdefault(k, []).append(place)
    for bucket in by_key.values():
        bucket.sort(key=lambda x: (-x.get("level", 0), x.get("name", "")))

    bundle = {
        "source": "https://htmlweb.ru/geo/",
        "countries": list(countries),
        "places": places,
        "by_key": by_key,
        "synonyms": synonyms_map,
    }
    return bundle


def write_bundle(bundle: dict, path: Path | None = None) -> Path:
    target = path or local_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(target, "wt", encoding="utf-8", compresslevel=9) as stream:
        json.dump(bundle, stream, ensure_ascii=False, separators=(",", ":"))
    global _LOCAL
    _LOCAL = None
    return target
