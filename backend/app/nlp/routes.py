"""Highway/route danger detection and purple corridor geometry.

Applied uniformly to every source and country: a non-informational alert that
names a highway/route draws a purple line along that route plus the usual
danger/alert marker.
"""

from __future__ import annotations

import re

from .gazetteer import find_named_localities, normalize_text

ROUTE_COLOR = "#a855f7"

# Major federal/international highway corridors in [lon, lat] order.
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
}

ROUTE_RE = re.compile(
    r"(?:трасс[аыиуе]|автотрасс[аыиуе]|шоссе|магистрал[ьи]|дорог[аеиу]|"
    r"\b[МMРR АAЕE][-\s]?\d{1,3}\b)",
    re.IGNORECASE,
)
CODE_RE = re.compile(r"\b([МMРR АAЕE])\s*[-–]?\s*(\d{1,3})\b", re.IGNORECASE)
CLEAR_RE = re.compile(
    r"отбой|снят[оы]|разрешен|вс[её] хорошо|спокойн|безопасн|чистое небо|"
    r"нарушений не зафиксировано",
    re.IGNORECASE,
)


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


def route_geometry(text: str, region: str) -> dict | None:
    """Resolve a purple line for the named route, or None."""
    lowered = normalize_text(text or "").replace("м", "м").replace("m", "м")
    code = CODE_RE.search(text or "")
    if code:
        key = ("м" if code.group(1).upper() in ("М", "M")
               else "р" if code.group(1).upper() in ("Р", "R")
               else "е" if code.group(1).upper() in ("Е", "E")
               else "а") + code.group(2)
        if key in ROUTE_PATHS:
            name, coords = ROUTE_PATHS[key]
            return {"name": name, "coords": [[lat, lon] for lon, lat in coords]}

    for key, (name, coords) in ROUTE_PATHS.items():
        # Match named routes like «Дон», «Крым», «Украина» too.
        short = name.split("«")[-1].rstrip("»").lower()
        if len(short) >= 4 and short in lowered:
            return {"name": name, "coords": [[lat, lon] for lon, lat in coords]}

    # No known highway code: connect named localities along the route.
    places = find_named_localities(text or "", region or None, limit=6)
    points = [[item[0].lat, item[0].lon] for item in places]
    if len(points) >= 2:
        return {"name": "маршрут", "coords": points}
    if len(points) == 1:
        lat, lon = points[0]
        return {"name": "маршрут", "coords": [[lat - 0.06, lon - 0.12],
                                              [lat, lon],
                                              [lat + 0.06, lon + 0.12]]}
    return None
