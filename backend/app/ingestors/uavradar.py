"""uavradar.live public events feed — real Ukrainian air alerts and UAV reports.

Endpoint: https://uavradar.live/api/events (public JSON, no token).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from ..nlp.extractor import extract_event
from ..nlp.gazetteer import (
    District,
    canonical_region,
    region_centre,
    find_district,
    find_place,
    find_region,
    locality_for_raion_ref,
    region_from_slug,
    reverse_geocode,
)
from ..schemas import Country, EventSubtype, EventType, RawEvent
from .base import Ingestor
from .http import fetch_changed

logger = logging.getLogger(__name__)
EVENTS_URL = "https://uavradar.live/api/events"

TYPE_MAP = {
    "fixation": (EventType.UAV_SIGHTING, EventSubtype.UNKNOWN, 0.75),
    "all_clear": (EventType.AIR_DEFENSE, EventSubtype.UNKNOWN, 0.7),
    "danger": (EventType.AIR_RAID_ALERT, EventSubtype.UNKNOWN, 0.7),
    "unknown": (EventType.OTHER, EventSubtype.UNKNOWN, 0.5),
}


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _place_location(place_name: str, text: str) -> tuple[float, float, Country, str] | None:
    """Resolve a feed's place label, falling back to the region centre."""
    found = find_place(f"{place_name} {text}")
    if found:
        return found.lat, found.lon, Country(found.country), canonical_region(found.region)
    located = find_region(place_name) or find_region(text)
    if located:
        country = Country.RU if located[0] in {
            "Автономная Республика Крым", "Донецкая Народная Республика",
            "Луганская Народная Республика", "Херсонская область",
            "Запорожская область", "Севастополь",
        } else Country.UA
        return located[1], located[2], country, canonical_region(located[0])
    return None


def _ukrainian_district(text: str, place_ref: str, region: str = ""):
    """Prefer a Ukrainian raion named in the message/feed reference."""
    candidate = text
    if place_ref.startswith("raion:"):
        # e.g. 'raion:cherkaska-oblast/звенигородський'
        slug = place_ref.split("/", 1)[-1].replace("-", " ")
        candidate = f"{slug} район {text}"
    district = find_district(candidate, region or None, prefer_country="UA")
    if district and region and canonical_region(district.region) != canonical_region(region):
        return None
    if district is None and place_ref.startswith("raion:") and region:
        city = locality_for_raion_ref(place_ref, canonical_region(region))
        if city:
            return District(
                name=city.name, region=canonical_region(region),
                lat=city.lat, lon=city.lon, stem=city.name.lower(),
            )
    return district


def _region_from_place_ref(place_ref: str) -> str:
    """'raion:kyivska-oblast/дніпровський' -> 'Киевская область'."""
    for prefix in ("raion:", "hromada:", "subject:"):
        if place_ref.startswith(prefix):
            head = place_ref.split("/", 1)[0][len(prefix):]
            return region_from_slug(head)
    return ""


class UavRadarIngestor(Ingestor):
    name = "uavradar.live"
    source = "uavradar.live"
    source_site = "https://uavradar.live/ru"
    health_url = EVENTS_URL

    def __init__(self) -> None:
        super().__init__(15)

    async def fetch(self) -> list[RawEvent]:
        try:
            response = await fetch_changed(EVENTS_URL, timeout=35)
            if response is None:
                return []
            response.raise_for_status()
            data = response.json()
        except Exception as exc:
            logger.warning("uavradar fetch failed: %s", exc)
            return []

        events: list[RawEvent] = []
        for item in data.get("events", [])[:1500]:
            text = item.get("text") or ""
            place = item.get("place") or {}
            place_name = place.get("name", "")
            place_ref = str(place.get("ref") or "")
            # Ukrainian feeds name Ukrainian districts; never let a stale
            # region label from the feed move the marker to Russia.
            ref_region = _region_from_place_ref(place_ref)
            ua_district = _ukrainian_district(text, place_ref, ref_region)
            msg_id = item.get("msgId", "")
            event_type, subtype, confidence = TYPE_MAP.get(
                item.get("type", "unknown"), TYPE_MAP["unknown"]
            )
            timestamp = parse_time(item.get("ts"))
            if timestamp is None:
                continue
            is_clear = item.get("type") == "all_clear"

            event = extract_event(
                text,
                source=f"uavradar.live:{item.get('source', '')}",
                source_url=self.source_site,
                default_country=Country.UA,
                timestamp=timestamp,
            )
            if event is None:
                # News-style alerts often lack keywords; geocode the place name itself.
                location = _place_location(place_name, text)
                if not location:
                    continue
                lat, lon, country, region_name = location
                event = RawEvent(
                    event_type=event_type,
                    subtype=subtype,
                    country=country,
                    lat=lat,
                    lon=lon,
                    region=region_name,
                    description=text[:400],
                    source=f"uavradar.live:{item.get('source', '')}",
                    source_url=self.source_site,
                    confidence=confidence,
                    timestamp=timestamp,
                    raw_text=text,
                )
            if ua_district:
                region_name = canonical_region(ua_district.region)
                event.region = region_name
                event.country = Country.UA
                event.lat, event.lon = ua_district.lat, ua_district.lon
                event.metadata["district"] = ua_district.name
                event.metadata["scope"] = "district"
                event.metadata["locations"] = [{
                    "type": "district",
                    "name": ua_district.name,
                    "district": ua_district.name,
                    "region": region_name,
                    "lat": ua_district.lat,
                    "lon": ua_district.lon,
                }]
            if ref_region and event.region != ref_region:
                event.region = ref_region
                event.country = Country.UA
                if event.lat is None or event.lon is None:
                    centre = region_centre(ref_region)
                    if centre:
                        event.lat, event.lon = centre
            if (
                ref_region and event.lat is not None and event.lon is not None
            ):
                zone = reverse_geocode(event.lat, event.lon)
                if (
                    zone
                    and canonical_region(zone["region"]) != canonical_region(ref_region)
                    and "море" not in ref_region.lower()
                ):
                    # A Ukrainian raion adjective can be matched by the global
                    # city index to a same-named locality in another oblast
                    # (e.g. "Богодухівський" -> Донецька область). Re-resolve
                    # the raion slug inside the region declared by place_ref.
                    locality = locality_for_raion_ref(place_ref, ref_region)
                    if locality:
                        event.lat, event.lon = locality.lat, locality.lon
                        event.metadata["locality"] = locality.name
                    else:
                        centre = region_centre(ref_region)
                        if centre:
                            event.lat, event.lon = centre
                    event.metadata.pop("district", None)
                    event.metadata["locations"] = []
            if event.region:
                event.region = canonical_region(event.region)
            if event.lat is None or event.lon is None:
                location = _place_location(place_name, text)
                if location:
                    event.lat, event.lon = location[0], location[1]
                    event.region = location[3]
                    event.country = location[2]
            if event.lat is None or event.lon is None:
                continue
            event.external_id = f"uav-{item.get('source', '')}-{msg_id}"
            if is_clear or "тривог нема" in text.lower() or "отбой" in text.lower():
                event.metadata["cancellation"] = True
                # Without these the frontend's clearCutoffs ignores the cancel
                # and raw markers of this type stay on the map until TTL.
                event.metadata["clear_region"] = True
                lowered = text.lower()
                if any(w in lowered for w in ("ракет", "авиац", "каб", "бомб")):
                    event.metadata["cancel_threat"] = "missile"
                elif any(w in lowered for w in ("бпла", "дрон", "uav", "тривог")):
                    event.metadata["cancel_threat"] = "uav"
            event.metadata["side"] = item.get("side", "")
            event.metadata["place_ref"] = place.get("ref", "")
            events.append(event)

        logger.info("uavradar.live: %d raw events", len(events))
        return events
