"""radar-map.ru public state feed — real Russian threat messages and region flags.

Endpoint: https://radar-map.ru/api/state (public JSON, no token).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from ..nlp.extractor import extract_event, parse_published
from ..nlp.gazetteer import (
    RU_REGION_CENTRES, canonical_region, find_region, geocode_point, reverse_geocode,
)
from ..schemas import Country, EventSubtype, EventType, RawEvent
from ..state import StateMarker
from .base import Ingestor
from .http import fetch_changed

logger = logging.getLogger(__name__)
STATE_URL = "https://radar-map.ru/api/state"


def flags_to_type(flags: dict) -> tuple[EventType, EventSubtype, float] | None:
    if flags.get("explosionOnRegion"):
        return EventType.STRIKE, EventSubtype.UNKNOWN, 0.7
    if flags.get("rocket") or flags.get("rocketOnRegion") or flags.get("rocket_level"):
        return EventType.MISSILE_THREAT, EventSubtype.UNKNOWN, 0.8
    if flags.get("uab") or flags.get("uabDim") or flags.get("uabFill"):
        return EventType.MISSILE_THREAT, EventSubtype.KAB, 0.8
    # МВШ / МРШ ("Опасность по МВШ со сбросами") is drawn by the source as a
    # separate balloon icon. The old parser silently dropped these markers.
    if flags.get("mvsh") or flags.get("mvshDim") or flags.get("mvshFill"):
        return EventType.OTHER, EventSubtype.BALLOON, 0.75
    if flags.get("fpv"):
        return EventType.UAV_SIGHTING, EventSubtype.FPV, 0.75
    if flags.get("bpla") or flags.get("bplaDim") or flags.get("bplaFill") or flags.get("bplaLaunchAnim"):
        return EventType.UAV_SIGHTING, EventSubtype.RECONNAISSANCE, 0.7
    if flags.get("aviation"):
        return EventType.MISSILE_THREAT, EventSubtype.CRUISE_MISSILE, 0.75
    if flags.get("pvo"):
        return EventType.AIR_DEFENSE, EventSubtype.UNKNOWN, 0.7
    if flags.get("danger") or flags.get("attention"):
        return EventType.AIR_RAID_ALERT, EventSubtype.UNKNOWN, 0.6
    return None


class RadarMapRuIngestor(Ingestor):
    name = "radar-map.ru"
    source = "radar-map.ru"
    source_site = "https://radar-map.ru/"
    health_url = STATE_URL

    def __init__(self) -> None:
        super().__init__(20)
        self._flagged_regions: set[str] = set()
        self._last_state_data: dict = {}

    @staticmethod
    def _cache_path() -> Path:
        return Path(os.environ.get("RM_STATE_CACHE", "site/data/rm_state.json"))

    def load_state_cache(self, path: Path | None = None) -> None:
        """Keep the last successful zone snapshot across restarts and 503s."""
        if self._last_state_data:
            return
        try:
            data = json.loads((path or self._cache_path()).read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("regions"):
                self._last_state_data = data
        except Exception:
            pass

    def _save_state_cache(self, data: dict) -> None:
        try:
            path = self._cache_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                           encoding="utf-8")
            tmp.replace(path)
        except Exception:
            pass

    async def fetch(self) -> list[RawEvent]:
        try:
            response = await fetch_changed(STATE_URL, timeout=30)
            print("radarmap fetch_changed:", response.status_code if response is not None else None,
                  len(response.content) if response is not None else 0, flush=True)
            if response is None:
                return []
            response.raise_for_status()
            data = response.json()
            print("radarmap messages:", len(data.get("recent_messages") or []), flush=True)
            self._last_state_data = data
            self._save_state_cache(data)
        except Exception as exc:
            logger.warning("radar-map.ru fetch failed: %s", exc)
            self.load_state_cache()
            return []

        events: list[RawEvent] = []

        # Region clears are handled by the state snapshot layer, not synthetic messages.

        # 1. Raw source messages (most valuable: exact text + timestamp + channel).
        for msg in data.get("recent_messages", [])[:500]:
            text = msg.get("text") or ""
            if not text:
                continue
            source = f"radar-map.ru:{msg.get('channel', 'unknown')}"
            if not msg.get("ts"):
                continue
            stamp = datetime.fromtimestamp(msg["ts"], tz=timezone.utc)
            event = extract_event(text, source=source, source_url="https://radar-map.ru/",
                                  default_country=Country.RU, timestamp=stamp)
            if event is None:
                # Radar messages often name an oblast rather than a city.
                located = find_region(text)
                if located:
                    event = RawEvent(
                        event_type=EventType.AIR_RAID_ALERT,
                        subtype=EventSubtype.UNKNOWN,
                        country=Country.RU,
                        region=located[0],
                        lat=located[1],
                        lon=located[2],
                        description=text[:400],
                        source=source,
                        source_url="https://radar-map.ru/",
                        confidence=0.65,
                        timestamp=stamp,
                        raw_text=text,
                    )
            if event:
                if event.lat is None or event.lon is None:
                    located = find_region(text)
                    if located:
                        event.lat, event.lon, event.region = located[1], located[2], located[0]
                if event.lat is None or event.lon is None:
                    continue
                event.external_id = f"rm-msg-{msg.get('msg_id')}"
                event.metadata["source_label"] = msg.get("source_label", "")
                events.append(event)
            else:
                # Informational source publications ("Всё хорошо", "Учения",
                # morning summaries) belong in the feed for all countries and
                # sources, never on the map as threat markers or shading.
                located = find_region(text)
                region = canonical_region(located[0]) if located else ""
                events.append(RawEvent(
                    event_type=EventType.OTHER,
                    subtype=EventSubtype.UNKNOWN,
                    country=Country.RU,
                    external_id="rm-info-" + str(
                        msg.get("msg_id") or hashlib.md5(text.encode("utf-8")).hexdigest()[:12]
                    ),
                    region=region,
                    lat=located[1] if located else 0.0,
                    lon=located[2] if located else 0.0,
                    description=text[:400],
                    source=source,
                    source_url=self.source_site,
                    confidence=0.6,
                    timestamp=stamp,
                    raw_text=text,
                    metadata={
                        "informational": True,
                        "no_map": True,
                        "feed_only": True,
                        "source_label": msg.get("source_label", ""),
                        "channel": msg.get("channel", ""),
                    },
                ))

        # 2. Cities with active flags give precise point coordinates.
        for city in data.get("cities", [])[:500]:
            mapped = flags_to_type(city)
            lat, lon = city.get("lat"), city.get("lon")
            if not mapped or not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
                continue
            event_type, subtype, confidence = mapped
            city_stamp = parse_published(str(city.get("source_text", "")))
            if city_stamp is None:
                continue
            events.append(
                RawEvent(
                    event_type=event_type,
                    subtype=subtype,
                    country=Country.RU,
                    external_id=f"rm-city-{city.get('key', city.get('name'))}",
                    region=city.get("region", ""),
                    lat=float(lat),
                    lon=float(lon),
                    description=f"{city.get('name', '')}: {city.get('source_text', '')}"[:400],
                    source=self.source,
                    source_url=self.source_site,
                    confidence=confidence,
                    timestamp=city_stamp,
                    raw_text=city.get("source_text", ""),
                    metadata={
                        "fade": "timeout" if event_type == EventType.UAV_SIGHTING else "explicit",
                    },
                )
            )

        # 3. Region-level flags, placed at the administrative centre.
        for region, flags in data.get("regions", {}).items():
            mapped = flags_to_type(flags)
            centre = RU_REGION_CENTRES.get(region)
            if not mapped or not centre:
                continue
            event_type, subtype, confidence = mapped
            region_stamp = parse_published(str(flags.get("source_text", ""))) or (
                datetime.fromtimestamp(flags["last_event_ts"], tz=timezone.utc)
                if flags.get("last_event_ts") else None
            )
            if region_stamp is None:
                continue
            events.append(
                RawEvent(
                    event_type=event_type,
                    subtype=subtype,
                    country=Country.RU,
                    external_id=f"rm-region-{region}",
                    region=region,
                    lat=centre[0],
                    lon=centre[1],
                    description=str(flags.get("source_text", ""))[:400],
                    source=self.source,
                    source_url=self.source_site,
                    confidence=confidence,
                    timestamp=region_stamp,
                    raw_text=str(flags.get("source_text", "")),
                    metadata={"fade": "timeout" if event_type == EventType.UAV_SIGHTING else "explicit"},
                )
            )

        # 4. Airport restriction markers published by the source itself. The
        #    text extractor cannot geocode them without this structured layer.
        for airport in data.get("airport_markers", []):
            if not airport.get("closed"):
                continue
            lat, lon = airport.get("lat"), airport.get("lon")
            if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
                continue
            text = str(airport.get("source_text") or airport.get("name") or "")
            stamp = parse_published(text)
            if stamp is None and airport.get("last_event_ts"):
                stamp = datetime.fromtimestamp(airport["last_event_ts"], tz=timezone.utc)
            if stamp is None:
                continue
            zone = reverse_geocode(float(lat), float(lon))
            events.append(RawEvent(
                event_type=EventType.OTHER,
                subtype=EventSubtype.AIRPORT_CLOSED,
                country=Country.RU,
                external_id=f"rm-airport-{airport.get('key', airport.get('name'))}",
                region=(zone and canonical_region(zone["region"])) or airport.get("city", ""),
                lat=float(lat), lon=float(lon),
                description=text[:400], source=self.source,
                source_url=self.source_site, confidence=0.8,
                timestamp=stamp, raw_text=text,
                metadata={"fade": "explicit"},
            ))

        logger.info("radar-map.ru: %d raw events from state", len(events))
        return events

    async def fetch_state(self) -> list[StateMarker]:
        """Read radar-map.ru's own rendered zones (regions, districts, cities)."""
        if not self._last_state_data:
            self.load_state_cache()
        data = self._last_state_data
        markers: list[StateMarker] = []
        now = datetime.now(timezone.utc)
        fade_ttl = float(data.get("bpla_icon_fade_sec") or 7200) / 60

        def threat_of(flags: dict) -> str | None:
            if flags.get("rocket") or flags.get("rocketOnRegion") or flags.get("rocket_level"):
                return "rocket"
            if flags.get("uab") or flags.get("uabDim") or flags.get("uabFill"):
                return "cab"
            if flags.get("mvsh") or flags.get("mvshDim") or flags.get("mvshFill"):
                return "balloon"
            if flags.get("fpv"):
                return "uav"
            if (flags.get("bpla") or flags.get("bplaDim") or flags.get("bplaFill")
                    or flags.get("bplaLaunchAnim") or flags.get("danger")):
                return "uav"
            if flags.get("attention"):
                return "attention"
            if flags.get("pvo") or flags.get("explosionOnRegion"):
                return "air_defense"
            return None

        for region, flags in data.get("regions", {}).items():
            threat = threat_of(flags)
            if not threat:
                continue
            region_stamp = parse_published(str(flags.get("source_text", ""))) or (
                datetime.fromtimestamp(flags["last_event_ts"], tz=timezone.utc)
                if flags.get("last_event_ts") else None
            )
            if region_stamp is None:
                continue
            markers.append(StateMarker(
                source=self.name, geo_key=f"RU|{region}|", threat=threat, scope="oblast",
                stamp=region_stamp,
                fade_ttl=fade_ttl,
                base_opacity=0.5 if flags.get("attention") or flags.get("bplaDim") else 1.0,
            ))
        for district_id, flags in data.get("districts", {}).items():
            threat = threat_of(flags)
            if not threat:
                continue
            name = flags.get("name_ru") or district_id
            region = flags.get("region_ru", "")
            district_stamp = parse_published(str(flags.get("source_text", ""))) or (
                datetime.fromtimestamp(flags["last_event_ts"], tz=timezone.utc)
                if flags.get("last_event_ts") else None
            )
            if district_stamp is None:
                continue
            # District flags carry no coordinates in the source JSON. Resolve
            # the district/town centre instead of falling back to the oblast
            # centre in _state_events(), which stacked every district icon on
            # one point (Kaluga, Smolensk, Tver, ...).
            clean = re.sub(r"\s*\([^)]*\)\s*", " ", name).strip()
            point = geocode_point(clean, region, "RU") or geocode_point(name, region, "RU")
            if point is None:
                continue
            lat, lon = point
            zone = reverse_geocode(lat, lon)
            if zone and region and canonical_region(zone["region"]) != canonical_region(region):
                continue
            markers.append(StateMarker(
                source=self.name, geo_key=f"RU|{region}|{name}", threat=threat,
                scope="district", region=region, district=name,
                lat=lat, lon=lon,
                stamp=district_stamp,
                fade_ttl=fade_ttl,
                base_opacity=0.5 if flags.get("attention") or flags.get("bplaDim") else 1.0,
            ))
        for city in data.get("cities", []):
            threat = threat_of(city)
            if not threat or city.get("lat") is None or city.get("lon") is None:
                continue
            city_stamp = parse_published(str(city.get("source_text", ""))) or (
                datetime.fromtimestamp(city["last_event_ts"], tz=timezone.utc)
                if city.get("last_event_ts") else None
            )
            if city_stamp is None:
                continue
            lat, lon = float(city["lat"]), float(city["lon"])
            zone = reverse_geocode(lat, lon)
            region = canonical_region(zone["region"]) if zone and zone["region"] else city.get("region", "")
            district = (zone and zone["district"]) or city.get("name", "")
            markers.append(StateMarker(
                source=self.name,
                geo_key=f"RU|{region}|{district}",
                threat=threat, scope="district",
                region=region, district=district,
                lat=lat, lon=lon,
                stamp=city_stamp,
                fade_ttl=fade_ttl,
                base_opacity=0.5 if city.get("attention") or city.get("bplaDim") else 1.0,
            ))
        return markers
