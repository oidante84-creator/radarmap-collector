"""radar-russia.ru public history feed — real Russian threat reports.

Endpoint: https://radar-russia.ru/api/history (public JSON; requires a browser
Referer header, no token). Messages go through the same chain/cancel parser as
other sources so all-clear reports close the corresponding events.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone

from ..nlp.extractor import extract_event
from ..nlp.gazetteer import (
    RU_REGION_CENTRES, canonical_region, find_all_regions, geocode_point,
)
from ..schemas import Country, EventSubtype, EventType, RawEvent
from .base import Ingestor
from .http import fetch_changed

logger = logging.getLogger(__name__)
HISTORY_URL = "https://radar-russia.ru/api/history"
REFERER = "https://radar-russia.ru/"

KIND_MAP = {
    "uav": (EventType.UAV_SIGHTING, EventSubtype.UNKNOWN, 0.75),
    "jet_uav": (EventType.UAV_SIGHTING, EventSubtype.RECONNAISSANCE, 0.75),
    "missile": (EventType.MISSILE_THREAT, EventSubtype.CRUISE_MISSILE, 0.85),
    "aviation_missile": (EventType.MISSILE_THREAT, EventSubtype.CRUISE_MISSILE, 0.8),
    "balloon": (EventType.OTHER, EventSubtype.UNKNOWN, 0.5),
    "pvo": (EventType.AIR_DEFENSE, EventSubtype.UNKNOWN, 0.75),
}


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class RadarRussiaIngestor(Ingestor):
    name = "radar-russia.ru"
    source = "radar-russia.ru"
    source_site = "https://radar-russia.ru/"
    health_url = HISTORY_URL

    def __init__(self) -> None:
        super().__init__(20)

    async def fetch(self) -> list[RawEvent]:
        try:
            response = await fetch_changed(HISTORY_URL, headers={"Referer": REFERER}, timeout=30)
            if response is None:
                return []
            response.raise_for_status()
            data = response.json()
        except Exception as exc:
            logger.warning("radar-russia.ru fetch failed: %s", exc)
            return []

        events: list[RawEvent] = []
        for item in data.get("history", [])[:200]:
            kind = item.get("kind", "")
            text = str(item.get("text", ""))
            stamp = parse_time(item.get("date"))
            if stamp is None:
                continue
            regions = [canonical_region(name) for name in (item.get("regions") or [])]
            mentioned = find_all_regions(text)
            regions = list(dict.fromkeys(regions + mentioned))
            if not regions:
                continue

            # The feed publishes authoritative `regions`/`districts`. Text
            # alone resolves "Первомайск" to Нижегородская область, so always
            # pass the source region as a geocoding hint.
            hint = regions[0] if regions else ""
            parsed = extract_event(
                text,
                source=self.source,
                source_url=self.source_site,
                default_country=Country.RU,
                timestamp=stamp,
                region_hint=hint,
            )
            all_clear = kind == "clear" or (parsed and parsed.metadata.get("cancellation"))

            # A cancellation closes every region named in the message.
            if all_clear:
                # Without a stable id these reports were inserted again on
                # every re-parsed payload and duplicated the chain history.
                clear_digest = hashlib.md5(text.encode("utf-8")).hexdigest()[:12]
                for region in regions[:3]:
                    centre = RU_REGION_CENTRES.get(region)
                    if not centre:
                        continue
                    events.append(
                        RawEvent(
                            event_type=EventType.AIR_DEFENSE,
                            country=Country.RU,
                            external_id=f"rr-clear-{clear_digest}-{region}",
                            region=region,
                            lat=centre[0],
                            lon=centre[1],
                            description=text[:400],
                            source=self.source,
                            source_url=self.source_site,
                            confidence=0.75,
                            timestamp=stamp,
                            raw_text=text,
                            metadata={
                                "cancellation": True,
                                "no_map": True,
                                "clear_region": True,
                                "cancel_threat": (
                                    "missile" if any(word in text.lower() for word in ("ракет", "авиацион"))
                                    else "uav" if any(word in text.lower() for word in ("бпла", "дрон"))
                                    else None
                                ),
                                "chain_type": (parsed.metadata.get("chain_type") if parsed else None),
                            },
                        )
                    )
                continue

            if parsed is not None:
                # Resolve a source-named district inside the source region.
                if (parsed.lat is None or parsed.lon is None) and hint:
                    for district in (item.get("districts") or []):
                        point = geocode_point(str(district), hint)
                        if point:
                            parsed.lat, parsed.lon = float(point[0]), float(point[1])
                            parsed.metadata["district"] = str(district)
                            break
                parsed.external_id = f"rr-{item.get('id', '')}"
                if regions:
                    parsed.region = canonical_region(regions[0])
                else:
                    parsed.region = canonical_region(parsed.region)
                parsed.metadata["status"] = item.get("status")
                parsed.metadata["source_regions"] = regions
                # Text-derived locations may name Russian same-named towns;
                # the feed's own regions/districts are authoritative.
                parsed.metadata["regions"] = [
                    {"name": name, "lat": RU_REGION_CENTRES[name][0],
                     "lon": RU_REGION_CENTRES[name][1]}
                    for name in regions if name in RU_REGION_CENTRES
                ]
                parsed.metadata.pop("locations", None)
                if parsed.lat is not None and parsed.lon is not None:
                    events.append(parsed)
                    continue

            event_type, subtype, confidence = KIND_MAP.get(
                kind, (EventType.OTHER, EventSubtype.UNKNOWN, 0.5)
            )
            region = regions[0]
            centre = RU_REGION_CENTRES.get(region)
            if not centre:
                continue
            events.append(
                RawEvent(
                    event_type=event_type,
                    subtype=subtype,
                    country=Country.RU,
                    external_id=f"rr-{item.get('id', '')}",
                    region=region,
                    lat=centre[0],
                    lon=centre[1],
                    description=text[:400],
                    source=self.source,
                    source_url=self.source_site,
                    confidence=confidence,
                    timestamp=stamp,
                    raw_text=text,
                    metadata={
                        "status": item.get("status"),
                        "districts": item.get("districts", []),
                        "chain_type": (parsed.metadata.get("chain_type") if parsed else None),
                        "fade": "timeout" if event_type == EventType.UAV_SIGHTING else "explicit",
                    },
                )
            )
        logger.info("radar-russia.ru: %d raw events", len(events))
        return events
