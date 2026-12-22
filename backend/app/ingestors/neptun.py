"""neptun.in.ua public radar API — real UAV/missile tracks with coordinates.

Endpoint: https://neptun.in.ua/api/data (public JSON, no token).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from ..nlp.gazetteer import canonical_region, resolve_direction_target, reverse_geocode
from ..schemas import Country, EventSubtype, EventType, RawEvent
from .base import Ingestor
from ..state import StateMarker
from .http import fetch_changed

logger = logging.getLogger(__name__)
DATA_URL = "https://neptun.in.ua/api/data"

THREAT_MAP = {
    "shahed": (EventType.UAV_SIGHTING, EventSubtype.SHAHED, 0.9),
    "raketa": (EventType.MISSILE_THREAT, EventSubtype.CRUISE_MISSILE, 0.9),
    "rocket": (EventType.MISSILE_THREAT, EventSubtype.CRUISE_MISSILE, 0.9),
    "fpv": (EventType.UAV_SIGHTING, EventSubtype.FPV, 0.8),
}


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class NeptunIngestor(Ingestor):
    name = "neptun.in.ua"
    source = "neptun.in.ua"
    source_site = "https://neptun.in.ua/radar-shahediv"
    health_url = DATA_URL

    def __init__(self) -> None:
        super().__init__(12)
        self._last_state_data: dict = {}

    def _state_stamp(self, marker: dict):
        for key in ("date", "last_seen", "last_seen_at", "ts", "time"):
            parsed = parse_time(marker.get(key))
            if parsed:
                return parsed
        return None

    async def fetch(self) -> list[RawEvent]:
        try:
            response = await fetch_changed(DATA_URL, timeout=25)
            if response is None:
                return []
            response.raise_for_status()
            data = response.json()
            self._last_state_data = data
        except Exception as exc:
            logger.warning("neptun.in.ua unreachable: %s", exc)
            # Keep the last known state: fetch_state() will keep serving the
            # last markers and their own TTL (30 min) will let them fade out
            # naturally, instead of the map blinking on every network timeout.
            return []

        markers = data.get("markers") or data.get("tracks") or []
        events: list[RawEvent] = []
        for marker in markers:
            lat, lon = marker.get("lat"), marker.get("lng")
            if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
                continue
            source_lat, source_lng = float(lat), float(lon)
            event_type, subtype, confidence = THREAT_MAP.get(
                str(marker.get("threat_type", "")).lower(),
                (EventType.UAV_SIGHTING, EventSubtype.RECONNAISSANCE, 0.7),
            )
            text = str(marker.get("text", ""))
            # The source's `threat_type` is a coarse class; its own message is
            # more specific ("FPV-дрон" labelled as shahed).
            if any(word in text.lower() for word in ("fpv", "фпв")):
                subtype = EventSubtype.FPV
            elif any(word in text.lower() for word in ("ракет", "raket")):
                event_type, subtype = EventType.MISSILE_THREAT, EventSubtype.CRUISE_MISSILE
            # "курсом на X" is a direction report, not a fixation at X. Draw it
            # as a low-confidence attention marker in the source's oblast.
            direction_report = bool(re.search(
                r"курсом на|в направлении|направлении на", text.lower()
            ))
            if direction_report and event_type == EventType.UAV_SIGHTING:
                subtype = EventSubtype.RECONNAISSANCE
            # A direction report must be drawn over the named locality, not at
            # the raw radar point that may sit across the border.
            target_locality = ""
            approximate_target = False
            if direction_report:
                resolved = resolve_direction_target(
                    text, marker.get("oblast") or marker.get("region") or region
                )
                if resolved:
                    target_locality = str(resolved["name"])
                    lat, lon = float(resolved["lat"]), float(resolved["lon"])
                    region = resolved["region"]
                    approximate_target = bool(resolved["approximate"])
            reported = marker.get("confidence_0_100")
            if isinstance(reported, (int, float)):
                confidence *= max(0.1, min(1.0, float(reported) / 100))
            if direction_report:
                confidence = min(confidence, 0.55)
            stamp = parse_time(marker.get("date")) or self._state_stamp(marker)
            if stamp is None:
                continue
            zone = reverse_geocode(float(lat), float(lon))
            # `oblast` is the source's oblast label; `place` alone is a village
            # and must never be used as the region when an oblast is present.
            oblast = marker.get("oblast") or marker.get("region") or ""
            region = canonical_region(
                oblast or (zone and zone["region"]) or marker.get("place") or ""
            ) or (zone and zone["region"]) or ""
            events.append(
                RawEvent(
                    event_type=event_type,
                    subtype=subtype,
                    country=Country.UA,
                    external_id=f"neptun-{marker.get('id') or marker.get('track_id') or ''}",
                    region=region,
                    lat=float(lat),
                    lon=float(lon),
                    description=text[:400],
                    source=self.source,
                    source_url=self.source_site,
                    confidence=confidence,
                    timestamp=stamp,
                    raw_text=text,
                    metadata={
                        "track_id": str(marker.get("id") or marker.get("track_id") or ""),
                        "geo_source": True,
                        "source_lat": source_lat,
                        "source_lng": source_lng,
                        "source_oblast": oblast,
                        "source_place": marker.get("place") or "",
                        "direction_report": direction_report,
                        "direction_target": target_locality,
                        "direction_approximate": approximate_target,
                        "is_estimated": bool(marker.get("is_estimated")),
                        "uncertainty_radius_km": marker.get("uncertainty_radius_km"),
                        "course_bearing": marker.get("course_bearing"),
                        "speed_kmh": marker.get("speed_kmh") or marker.get("computed_speed_kmh"),
                        "trajectory": marker.get("trajectory"),
                        "count": marker.get("count"),
                        "positions": marker.get("positions", []),
                    },
                )
            )
        logger.info("neptun: %d tracks", len(events))
        return events

    async def fetch_state(self) -> list[StateMarker]:
        data = self._last_state_data
        result: list[StateMarker] = []
        for marker in data.get("markers") or data.get("tracks") or []:
            if not isinstance(marker.get("lat"), (int, float)) or not isinstance(marker.get("lng"), (int, float)):
                continue
            lat, lon = float(marker["lat"]), float(marker["lng"])
            zone = reverse_geocode(lat, lon)
            # The source often leaves `region` empty and puts a village name
            # in `place`. Resolve the real oblast/raion from the map polygons.
            oblast = marker.get("oblast") or marker.get("region") or ""
            region = canonical_region(
                oblast or (zone and zone["region"]) or marker.get("place") or ""
            ) or (zone and zone["region"]) or ""
            district = (zone and zone["district"]) or marker.get("place") or ""
            stamp = parse_time(marker.get("date")) or self._state_stamp(marker)
            if stamp is None:
                continue
            threat = {"shahed": "uav", "raketa": "rocket", "rocket": "rocket"}.get(
                str(marker.get("threat_type", "")).lower(), "uav")
            result.append(StateMarker(
                source=self.name,
                geo_key=f"UA|{region}|{district}",
                threat=threat, scope="district", region=region,
                district=district,
                lat=lat, lon=lon,
                stamp=stamp,
                fade_ttl=30.0,
            ))
        return result
