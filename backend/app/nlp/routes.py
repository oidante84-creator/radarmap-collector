"""Highway/route danger detection and realistic purple corridor geometry.

Applied uniformly to every source and country: a non-informational alert that
names a highway/route, or a pair of localities linked by «трасса», draws a
purple line following the real road bends plus the usual danger/alert marker.
The road polylines are derived from OpenStreetMap routing and shipped with the
app so every platform works offline and identically.
"""

from __future__ import annotations

import heapq
import json
import math
import re
from pathlib import Path

from .gazetteer import canonical_region, find_named_localities, find_settlement, normalize_text

ROUTE_COLOR = "#a855f7"

# Legacy coarse corridors (fallback when a code is not covered by road_paths.json).
# Coordinates are [lon, lat].
ROUTE_PATHS: dict[str, tuple[str, list[list[float]]]] = {
    "м4": ("М-4 «Дон»", [[37.62, 55.75], [38.20, 54.50], [39.20, 51.67],
                          [39.70, 49.60], [40.40, 47.23], [39.70, 45.04],
                          [38.98, 44.72], [37.60, 44.80]]),
    "м3": ("М-3 «Украина»", [[37.62, 55.75], [36.60, 54.50], [35.50, 53.50],
                              [34.50, 52.50], [33.40, 51.50], [32.00, 50.50],
                              [30.52, 50.45]]),
    "м2": ("М-2 «Крым»", [[37.62, 55.75], [37.50, 54.00], [37.80, 52.50],
                           [38.00, 51.00], [37.80, 49.50], [37.60, 48.00],
                           [35.10, 45.40], [34.10, 44.95]]),
    "м1": ("М-1 «Беларусь»", [[37.62, 55.75], [36.00, 55.80], [33.50, 55.20],
                               [31.00, 54.50], [30.30, 53.90]]),
    "м5": ("М-5 «Урал»", [[37.62, 55.75], [39.00, 55.00], [40.40, 54.00],
                           [42.00, 53.20], [44.00, 52.50], [46.00, 51.50],
                           [49.00, 50.20], [51.50, 49.20], [55.00, 48.00]]),
    "м6": ("М-6 «Каспий»", [[37.62, 55.75], [39.50, 55.20], [42.00, 54.50],
                             [44.50, 53.50], [46.30, 52.00], [48.00, 46.35]]),
    "м7": ("М-7 «Волга»", [[37.62, 55.75], [39.50, 56.10], [42.00, 56.30],
                            [44.00, 56.30], [46.00, 56.30], [48.50, 55.80]]),
    "м8": ("М-8 «Холмогоры»", [[37.62, 55.75], [38.50, 56.50], [40.50, 57.50],
                                [42.00, 58.50], [44.50, 59.50], [40.50, 64.50]]),
    "м11": ("М-11 «Нева»", [[37.62, 55.75], [35.80, 56.20], [34.50, 57.00],
                             [32.50, 58.50], [30.50, 59.90]]),
    "р23": ("Р-23 «Псков»", [[37.62, 55.75], [34.50, 56.50], [31.50, 57.80],
                              [28.50, 58.00], [27.50, 57.80]]),
    "е105": ("E-105", [[37.62, 55.75], [38.20, 54.50], [39.20, 51.67],
                        [39.70, 49.60], [40.40, 47.23], [38.98, 44.72]]),
    "н30": ("Н-30 (Василівка — Токмак)", [[35.17, 47.26], [35.36, 47.18],
                                          [35.51, 47.08], [35.62, 47.17],
                                          [35.71, 47.25], [35.77, 47.40]]),
}

# No literal space in the character class: timestamps such as «09:36 МСК»
# previously matched the route-code branch and produced false route lines.
ROUTE_WORD_RE = re.compile(
    r"трасс[аыиуе]|автотрасс[аыиуе]|шоссе|магистрал[ьи]|дорог[аеиу]",
    re.IGNORECASE,
)
CODE_RE = re.compile(r"\b([МMРRНHАAЕE])\s*[-–]?\s*(\d{1,3})\b", re.IGNORECASE)
ROUTE_RE = re.compile(
    r"(?:трасс[аыиуе]|автотрасс[аыиуе]|шоссе|магистрал[ьи]|дорог[аеиу]|"
    r"\b[МMРRНHАAЕE]\s*[-–]\s*\d{1,3}\b|\b[МMРRНHАAЕE]\d{1,3}\b)",
    re.IGNORECASE,
)
CLEAR_RE = re.compile(
    r"отбой|відбій|скасовано|снят[оы]|разрешен|вс[её] хорошо|спокойн|безопасн|чистое небо|"
    r"нарушений не зафиксировано",
    re.IGNORECASE,
)

# «Трасса Новобогдановка -Мелитополь», «трасса A — B», «трасса A на B»
PLACE = r"[А-Яа-яІіЇїЄєҐґA-Za-z][А-Яа-яІіЇїЄєҐґA-Za-z'\-]*"
PAIR_WORD_RE = re.compile(
    rf"трасс[аыиуе]?\s+({PLACE})\s*(?:[-–—→]|->|\s+на\s+|\s+до\s+)\s*({PLACE})",
    re.IGNORECASE,
)
# «Межводное- Черноморское Вдоль трассы...»: the route word may follow the pair.
ANY_PAIR_RE = re.compile(
    rf"(?<![\w\-])({PLACE}(?:\s+{PLACE})?)\s*[-–—→]\s*({PLACE})",
    re.IGNORECASE,
)
ALONG_ROUTE_RE = re.compile(
    r"вдоль\s+трасс[аыиуе]|по\s+трасс[аыиуе]|на\s+трасс[аыиуе]|через\s+трасс[аыиуе]",
    re.IGNORECASE,
)
DIRECTION_RE = re.compile(
    rf"(?:в\s+направлении|у\s+напрямку|по\s+направлению)\s+({PLACE}(?:\s+{PLACE})?)",
    re.IGNORECASE,
)
TRAFFIC_RE = re.compile(rf"трасс[аыиуе]\s+на\s+({PLACE})", re.IGNORECASE)
TRAILING_NOISE_RE = re.compile(
    r"\s+(?:опасность|тревога|бпла|уав|уаб|ракет|зона|область|край|республика|рф|украина|україна|мск)$",
    re.IGNORECASE,
)

# Approximate contact-line reference points (lon, lat), used only to choose
# which end of a road near a city faces the front line. Not a live LBS layer.
LBS_LINE: tuple[tuple[float, float], ...] = (
    (32.61, 46.64), (33.68, 46.43), (34.70, 46.78), (35.17, 47.26),
    (35.71, 47.25), (36.15, 47.72), (36.55, 47.95), (37.05, 48.20),
    (37.55, 47.73), (37.82, 48.02), (37.55, 47.10),
)

_ROAD_CACHE: list[dict] | None = None
_GRAPH_CACHE: tuple[list[tuple[float, float]], list[tuple[int, int, float]]] | None = None
_OSRM_CACHE: dict[tuple, list[list[float]]] = {}


def _haversine(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Distance in km between (lat, lon) pairs."""
    lat1, lon1 = a
    lat2, lon2 = b
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def _road_polylines() -> list[dict]:
    """Load real road polylines as {'name', 'coords': [[lat, lon], ...]}."""
    global _ROAD_CACHE
    if _ROAD_CACHE is not None:
        return _ROAD_CACHE
    path = Path(__file__).resolve().parent.parent / "data" / "road_paths.json"
    roads: list[dict] = []
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            for item in raw:
                coords = item.get("coords") or []
                latlon = [[float(lat), float(lon)] for lon, lat in coords
                          if isinstance(lon, (int, float)) and isinstance(lat, (int, float))]
                if len(latlon) >= 2:
                    roads.append({"name": item.get("name") or "маршрут", "coords": latlon})
        except (ValueError, OSError):
            roads = []
    _ROAD_CACHE = roads
    return roads


def _graph() -> tuple[list[tuple[float, float]], list[tuple[int, int, float]]]:
    """Adjacency list built from all embedded road polylines."""
    global _GRAPH_CACHE
    if _GRAPH_CACHE is not None:
        return _GRAPH_CACHE
    nodes: list[tuple[float, float]] = []
    edges: list[tuple[int, int, float]] = []
    for road in _road_polylines():
        coords = road["coords"]
        start = len(nodes)
        nodes.extend((float(lat), float(lon)) for lat, lon in coords)
        for i in range(len(coords) - 1):
            w = _haversine(nodes[start + i], nodes[start + i + 1])
            if w > 0:
                edges.append((start + i, start + i + 1, w))
                edges.append((start + i + 1, start + i, w))
    _GRAPH_CACHE = (nodes, edges)
    return _GRAPH_CACHE


def _nearest_node(point: tuple[float, float], nodes: list[tuple[float, float]]) -> int:
    return min(range(len(nodes)), key=lambda i: _haversine(point, nodes[i]))


def _shortest_road(a: tuple[float, float], b: tuple[float, float]) -> list[list[float]] | None:
    """Dijkstra over the embedded road network between two (lat, lon) points."""
    nodes, edges = _graph()
    if not nodes:
        return None
    src, dst = _nearest_node(a, nodes), _nearest_node(b, nodes)
    if src == dst:
        return [[a[0], a[1]], [b[0], b[1]]]
    adj: dict[int, list[tuple[int, float]]] = {}
    for u, v, w in edges:
        adj.setdefault(u, []).append((v, w))
    dist = {src: 0.0}
    prev: dict[int, int] = {}
    heap = [(0.0, src)]
    while heap:
        d, u = heapq.heappop(heap)
        if d > dist.get(u, float("inf")):
            continue
        if u == dst:
            break
        for v, w in adj.get(u, ()):
            nd = d + w
            if nd < dist.get(v, float("inf")):
                dist[v] = nd
                prev[v] = u
                heapq.heappush(heap, (nd, v))
    if dst not in prev or _haversine(a, nodes[src]) > 35 or _haversine(b, nodes[dst]) > 35:
        return _osrm_road(a, b)
    path = [dst]
    while path[-1] != src:
        path.append(prev[path[-1]])
    path.reverse()
    coords = [[a[0], a[1]]] + [[nodes[i][0], nodes[i][1]] for i in path] + [[b[0], b[1]]]
    return _dedupe_coords(coords)


def _osrm_road(a: tuple[float, float], b: tuple[float, float]) -> list[list[float]] | None:
    """Fetch real road bends from OSRM for pairs outside the embedded network.

    Cached in memory for the lifetime of the collector; offline apps silently
    fall back to the embedded road graph.
    """
    key = (round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3))
    if key in _OSRM_CACHE:
        return _OSRM_CACHE[key]
    if _haversine(a, b) > 250:
        return None
    try:
        import json as _json
        import urllib.request
        url = (
            "https://router.project-osrm.org/route/v1/driving/"
            f"{a[1]},{a[0]};{b[1]},{b[0]}?overview=simplified&geometries=geojson"
        )
        with urllib.request.urlopen(url, timeout=2.5) as resp:
            data = _json.load(resp)
        if data.get("code") == "Ok" and data.get("routes"):
            coords = data["routes"][0]["geometry"]["coordinates"]
            # OSRM returns [lon, lat]; simplify to keep the payload compact.
            latlon = _dedupe_coords([[float(lat), float(lon)] for lon, lat in coords])
            if len(latlon) > 30:
                latlon = [latlon[i] for i in range(0, len(latlon), max(1, len(latlon) // 30))] + [latlon[-1]]
            _OSRM_CACHE[key] = latlon
            return latlon
    except Exception:
        pass
    _OSRM_CACHE[key] = []
    return None


def _dedupe_coords(coords: list[list[float]]) -> list[list[float]]:
    out: list[list[float]] = []
    for pt in coords:
        if not out or math.hypot(pt[0] - out[-1][0], pt[1] - out[-1][1]) > 0.0008:
            out.append(pt)
    return out


def _subpoly_near(
    coords: list[list[float]], point: tuple[float, float], max_km: float = 25.0
) -> int | None:
    """Index of the closest point of a polyline to the given location."""
    best_i, best_d = None, float("inf")
    for i, (lat, lon) in enumerate(coords):
        d = _haversine(point, (lat, lon))
        if d < best_d:
            best_i, best_d = i, d
    return best_i if best_d <= max_km else None


def _lbs_anchor(point: tuple[float, float]) -> tuple[float, float]:
    """Closest point on the contact-line reference polyline (lon, lat -> lat, lon)."""
    best = LBS_LINE[0]
    best_d = float("inf")
    for i in range(len(LBS_LINE) - 1):
        a, b = LBS_LINE[i], LBS_LINE[i + 1]
        dx, dy = b[0] - a[0], b[1] - a[1]
        norm = dx * dx + dy * dy
        t = 0.0 if norm == 0 else max(0.0, min(1.0,
            ((point[1] - a[0]) * dx + (point[0] - a[1]) * dy) / norm))
        proj = (a[0] + t * dx, a[1] + t * dy)
        d = _haversine(point, (proj[1], proj[0]))
        if d < best_d:
            best_d, best = d, proj
    return (best[1], best[0])


def _road_toward_lbs(
    target: tuple[float, float], region: str, route_code: str = ""
) -> dict | None:
    """Clip a real road segment that passes through `target` from the LBS side."""
    anchor = _lbs_anchor(target)
    target_region = canonical_region(region) if region else ""
    best: dict | None = None
    best_score = float("inf")
    for road in _road_polylines():
        coords = road["coords"]
        idx = _subpoly_near(coords, target, max_km=18.0)
        if idx is None:
            continue
        name = road["name"]
        # If the message names a route code, prefer a matching corridor.
        code_bonus = 0.0
        if route_code:
            key = re.sub(r"[-–\s]", "", route_code).lower()
            norm_name = re.sub(r"[-–\s]", "", name.lower())
            if key in norm_name or key in name.lower():
                code_bonus = -25.0
        for direction in (-1, 1):
            segment: list[list[float]] = []
            i = idx
            while 0 <= i < len(coords) and len(segment) < 80:
                segment.append(coords[i])
                if _haversine((coords[i][0], coords[i][1]), target) > 55:
                    break
                i += direction
            if len(segment) < 2:
                continue
            # Keep the segment inside the oblast of the named city/district.
            if target_region:
                from .gazetteer import reverse_geocode
                inside = [
                    pt for pt in segment
                    if (z := reverse_geocode(pt[0], pt[1]))
                    and canonical_region(z["region"]) == target_region
                ]
                if len(inside) < 2:
                    continue
                segment = inside
            far = segment[-1]
            # Penalise segments drifting away from the closest LBS reference.
            score = _haversine((far[0], far[1]), anchor) + code_bonus
            if score < best_score:
                best_score = score
                # Both directions start at the city and walk outward; order
                # from the LBS side toward/through the city.
                segment.reverse()
                best = {"name": name if not route_code else f"{route_code} · {name}",
                        "coords": _dedupe_coords(segment)}
    return best


_CODE_CHAIN_RE = re.compile(
    r"\b([МMРRНHТTЕE])\s*[-–]\s*(\d{2,3})\b",
    re.IGNORECASE,
)


def _route_code_chain(text: str, region: str, country: str | None) -> dict | None:
    """«Р-280 Червоное Поле - Осипенко - Приморск - ...»: follow the chain."""
    match = _CODE_CHAIN_RE.search(text or "")
    if not match:
        return None
    code = match.group(1).upper() + "-" + match.group(2)
    tail = (text or "")[match.end():]
    # Stop at region label / alert wording.
    tail = re.split(
        r"(?:опасность|тревога|фиксац|бпла|бэк|запорожская|херсонская|"
        r"днепропетровская|республика|область|край|рф|украина|мск)",
        tail, maxsplit=1, flags=re.IGNORECASE,
    )[0]
    parts = [p.strip(" .,:;-–—\n\t") for p in re.split(r"[-–—,]|\s+", tail) if p.strip(" .,:;-–—\n\t")]
    resolved: list = []
    for part in parts:
        if len(part) < 4:
            continue
        place = _resolve_place(part, region, country)
        if place is None:
            continue
        if resolved and abs(resolved[-1].lat - place.lat) < 0.005 and abs(resolved[-1].lon - place.lon) < 0.005:
            continue
        resolved.append(place)
        if len(resolved) >= 10:
            break
    if len(resolved) < 2:
        return None
    coords: list[list[float]] = []
    for a, b in zip(resolved, resolved[1:]):
        seg = _shortest_road((a.lat, a.lon), (b.lat, b.lon))
        if not seg:
            return None
        coords.extend(seg if not coords else seg[1:])
    coords = _dedupe_coords(coords)
    if len(coords) < 4:
        return None
    return {"name": f"{code} · {resolved[0].name} — {resolved[-1].name}", "coords": coords}


def is_route_alert(text: str, metadata: dict | None = None) -> bool:
    """True for a danger/alert report mentioning a highway/route."""
    meta = metadata or {}
    if (meta.get("informational") or meta.get("no_map")
            or meta.get("cancellation") or meta.get("clear_region")):
        return False
    lowered = (text or "").lower()
    if CLEAR_RE.search(lowered):
        return False
    return bool(ROUTE_RE.search(lowered))


def _resolve_place(name: str, region: str, country: str | None = None):
    """Resolve a place name from a route endpoint/direction phrase."""
    cleaned = re.sub(r"^(город|г\.|пос\.|п\.|с\.|село|район|р-н)\s+", "", name.strip(), flags=re.IGNORECASE)
    cleaned = TRAILING_NOISE_RE.sub("", cleaned).strip(" .,;-–—")
    if not cleaned:
        return None
    loc = find_settlement(cleaned, region or None, country, fuzzy=True)
    if loc is not None:
        return loc
    found = find_named_localities(cleaned, region or None, limit=2)
    return found[0][0] if found else None


def route_geometry(
    text: str,
    region: str,
    country: str | None = None,
    metadata: dict | None = None,
) -> dict | None:
    """Resolve a road-following purple line for the named route, or None."""
    if not is_route_alert(text, metadata):
        return None
    lowered = normalize_text(text or "")
    meta = metadata or {}
    # A BЭК / bridge-designation message mentioning «Крымский мост» must not
    # be mistaken for the «М-2 Крым» highway corridor.
    if meta.get("event_type") in ("maritime",) or (
        re.search(r"бэк|безэкипажн.*катер", lowered)
        and not ROUTE_WORD_RE.search(lowered)
    ):
        return None

    code_match = CODE_RE.search(text or "")
    route_code = ""
    if code_match:
        first = code_match.group(1).upper()
        route_code = first + code_match.group(2)
        key = ("м" if first in ("М", "M")
               else "р" if first in ("Р", "R")
               else "е" if first in ("Е", "E")
               else "н" if first in ("Н", "H")
               else "а") + code_match.group(2)
        # Only known codes that actually name a highway, never time fragments.
        if key in ROUTE_PATHS and not ROUTE_WORD_RE.search(lowered):
            name, coords = ROUTE_PATHS[key]
            return {"name": name, "coords": [[lat, lon] for lon, lat in coords]}

    # 1) Explicit «трасса A - B» / «трасса A на B»: follow real road bends
    #    between the two named localities.
    pair = PAIR_WORD_RE.search(text or "")
    if pair:
        a = _resolve_place(pair.group(1), region, country)
        b = _resolve_place(pair.group(2), region, country)
        if a is not None and b is not None and _haversine((a.lat, a.lon), (b.lat, b.lon)) >= 2:
            coords = _shortest_road((a.lat, a.lon), (b.lat, b.lon))
            if coords:
                return {"name": f"трасса {a.name} — {b.name}", "coords": coords}
        # Fall back to any resolvable named localities in the sentence.
        places = find_named_localities(pair.group(0), region or None, limit=4)
        if len(places) >= 2:
            p1, p2 = places[0][0], places[1][0]
            coords = _shortest_road((p1.lat, p1.lon), (p2.lat, p2.lon))
            if coords:
                return {"name": f"трасса {p1.name} — {p2.name}", "coords": coords}

    # 1a) «Р-280 Червоное Поле - Осипенко - ...» — named highway with an
    #     explicit chain of localities along it.
    chained = _route_code_chain(text or "", region, country)
    if chained:
        return chained

    # 1b) «Межводное- Черноморское Вдоль трассы ...» — an explicit pair of
    #     localities linked by a dash with a route phrase in the message.
    if ROUTE_WORD_RE.search(text or "") or ALONG_ROUTE_RE.search(text or ""):
        for match in ANY_PAIR_RE.finditer(text or ""):
            a = _resolve_place(match.group(1), region, country)
            b = _resolve_place(match.group(2), region, country)
            if a is None or b is None or _haversine((a.lat, a.lon), (b.lat, b.lon)) < 2:
                continue
            coords = _shortest_road((a.lat, a.lon), (b.lat, b.lon))
            if coords:
                return {"name": f"трасса {a.name} — {b.name}", "coords": coords}

    # 2) «трасса ... в направлении <город или район>» / «Трасса Р-28 в направлении ...»
    direction = DIRECTION_RE.search(text or "")
    if direction and (ROUTE_WORD_RE.search(lowered) or route_code):
        dest = _resolve_place(direction.group(1), region, country)
        if dest is not None:
            dest_region = dest.region or region
            line = _road_toward_lbs((dest.lat, dest.lon), dest_region, route_code)
            if line:
                return line
            # If no embedded road reaches the target, draw a short segment
            # from the LBS side toward the city (within its oblast).
            anchor = _lbs_anchor((dest.lat, dest.lon))
            if _haversine(anchor, (dest.lat, dest.lon)) < 90:
                return {"name": f"трасса в направлении {dest.name}",
                        "coords": [[anchor[0], anchor[1]], [dest.lat, dest.lon]]}
            return None

    # 3) «трасса на <город>»
    target = TRAFFIC_RE.search(text or "")
    if target:
        dest = _resolve_place(target.group(1), region, country)
        if dest is not None:
            line = _road_toward_lbs((dest.lat, dest.lon), dest.region or region, route_code)
            if line:
                return line
            anchor = _lbs_anchor((dest.lat, dest.lon))
            return {"name": f"трасса на {dest.name}",
                    "coords": [[anchor[0], anchor[1]], [dest.lat, dest.lon]]}

    # 4) Named route title in quotes, e.g. «трасса Дон», «шоссе Таврида».
    for item in _road_polylines():
        short = item["name"].split("«")[-1].rstrip("»").split("(")[0].strip().lower()
        if len(short) >= 4 and re.search(rf"«?{re.escape(short)}»?", lowered):
            return {"name": item["name"], "coords": item["coords"]}

    # 5) Any two named localities in a route report: connect along real road.
    places = find_named_localities(text or "", region or None, limit=6)
    points = [(item[0].lat, item[0].lon) for item in places]
    if len(points) >= 2:
        coords = _shortest_road(points[0], points[1])
        if coords:
            return {"name": f"трасса {places[0][0].name} — {places[1][0].name}", "coords": coords}
    return None
