"""Front line (ЛБС) from the public «Карта СВО» free map layer.

The source publishes a dated layer of control-territory geometry. Features
named «ЛБС» are LineStrings; they are rendered as a thin bright-green line,
separately from event markers. Only the source's own geometry is used.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from urllib.parse import quote

from ..schemas import Country, EventSubtype, EventType, Geometry, RawEvent
from .base import Ingestor
from .http import fetch_url

logger = logging.getLogger(__name__)

BASE = "https://xn--80acvidv.xn----7sbaj0b2akkg.xn--p1ai"
TIMELINE_URL = f"{BASE}/v0/api/timeline"
LAYER = "Контроль территории"
MAX_POINTS = 200
_PAIR_RE = re.compile(r"\((-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)")


def parse_line(data: str) -> list[list[float]]:
    """Convert the source's `((lon, lat, 0), ...)` string into GeoJSON pairs."""
    points: list[list[float]] = []
    for lon_text, lat_text in _PAIR_RE.findall(data or ""):
        lon, lat = round(float(lon_text), 4), round(float(lat_text), 4)
        if not (-180 <= lon <= 180 and -90 <= lat <= 90):
            continue
        point = [lon, lat]
        if not points or point != points[-1]:
            points.append(point)
    return _simplify(points, MAX_POINTS)


def _perpendicular(point: list[float], start: list[float], end: list[float]) -> float:
    dx, dy = end[0] - start[0], end[1] - start[1]
    if dx == 0 and dy == 0:
        return ((point[0] - start[0]) ** 2 + (point[1] - start[1]) ** 2) ** 0.5
    return abs(dy * point[0] - dx * point[1] + end[0] * start[1] - end[1] * start[0]) / (
        (dx * dx + dy * dy) ** 0.5
    )


def _simplify(points: list[list[float]], limit: int, tolerance: float = 0.002) -> list[list[float]]:
    """Douglas–Peucker: keep the front-line shape with far fewer points."""
    if len(points) <= 2:
        return points
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        first, last = stack.pop()
        peak, distance = -1, tolerance
        for index in range(first + 1, last):
            value = _perpendicular(points[index], points[first], points[last])
            if value > distance:
                peak, distance = index, value
        if peak >= 0:
            keep[peak] = True
            stack.append((first, peak))
            stack.append((peak, last))
    result = [point for point, flag in zip(points, keep) if flag]
    if len(result) > limit:
        stride = len(result) / limit
        result = [result[min(len(result) - 1, int(index * stride))]
                  for index in range(limit)]
    return result


class SvoLbsIngestor(Ingestor):
    name = "svo-lbs"
    source = "svo-lbs"
    source_site = f"{BASE}/free/"
    health_url = TIMELINE_URL

    def __init__(self) -> None:
        super().__init__(3600)  # the line changes slowly; refresh hourly

    async def fetch(self) -> list[RawEvent]:
        try:
            timeline_response = await fetch_url(TIMELINE_URL, timeout=40)
            dates = timeline_response.json()
            if not isinstance(dates, list) or not dates:
                return []
            latest = str(dates[-1])
            url = f"{BASE}/v0/api/layer/{quote(LAYER)}/{quote(latest)}"
            layer_response = await fetch_url(url, timeout=90)
            features = layer_response.json()
            if not isinstance(features, list):
                return []
        except Exception as exc:
            logger.warning("svo-lbs fetch failed: %s", exc)
            return self._fallback_events()

        now = datetime.now(timezone.utc)
        events: list[RawEvent] = []
        for feature in features:
            if feature.get("NAME") != "ЛБС" or feature.get("GEOM_TYPE") != "LineString":
                continue
            points = parse_line(str(feature.get("DATA") or ""))
            if len(points) < 2:
                continue
            feature_id = str(feature.get("ID") or "")
            events.append(RawEvent(
                event_type=EventType.OTHER,
                subtype=EventSubtype.UNKNOWN,
                country=Country.UA,
                external_id=f"svo-lbs-{feature_id}",
                region="",
                scope="line",
                geometry=Geometry(type="LineString", coordinates=points),
                description="Линия боевого разграничения",
                source=self.source,
                source_url=self.source_site,
                confidence=0.95,
                timestamp=now,
                raw_text="Линия боевого разграничения (ЛБС)",
                metadata={
                    "map_layer": "lbs",
                    "line_color": "#39ff14",
                    "line_width": 2,
                    "source_date": latest,
                    "source_id": feature_id,
                    "fade": "timeout",
                    "fade_ttl": 180,
                },
            ))
        logger.info("svo-lbs: %d line segments", len(events))
        return events

    @staticmethod
    def _fallback_events() -> list[RawEvent]:
        """Offline/healthy fallback: bundled last known ЛБС geometry."""
        import json
        from pathlib import Path

        path = Path(__file__).resolve().parent.parent / "data" / "lbs_line.json"
        if not path.is_file():
            return []
        try:
            bundle = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        now = datetime.now(timezone.utc)
        events: list[RawEvent] = []
        for index, points in enumerate(bundle.get("segments") or []):
            if len(points) < 2:
                continue
            events.append(RawEvent(
                event_type=EventType.OTHER, subtype=EventSubtype.UNKNOWN,
                country=Country.UA, external_id=f"svo-lbs-fallback-{index}",
                region="", scope="line",
                geometry=Geometry(type="LineString", coordinates=points),
                description="Линия боевого разграничения",
                source="svo-lbs", source_url=SvoLbsIngestor.source_site,
                confidence=0.9, timestamp=now,
                raw_text="Линия боевого разграничения (ЛБС)",
                metadata={
                    "map_layer": "lbs", "line_color": "#39ff14", "line_width": 2,
                    "source_date": bundle.get("source_date", ""),
                    "source_id": f"fallback-{index}",
                    "fade": "timeout", "fade_ttl": 180,
                },
            ))
        logger.info("svo-lbs fallback: %d line segments", len(events))
        return events
