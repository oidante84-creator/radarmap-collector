"""alerts.com.ua public oblast alert API — real Ukrainian air-raid alerts.

Endpoint: https://alerts.com.ua/api/states (public JSON, no token).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from ..nlp.gazetteer import RU_REGION_CENTRES, canonical_region
from ..schemas import Country, EventSubtype, EventType, RawEvent
from .base import Ingestor
from ..state import StateMarker
from .http import fetch_changed

logger = logging.getLogger(__name__)
STATES_URL = "https://alerts.com.ua/api/states"
# A source alert whose `changed` timestamp is older than 6 hours is stale
# state, not a new publication; never substitute datetime.now() for it.
MAX_ALERT_AGE = timedelta(hours=6)

OBLAST_CENTRES: dict[str, tuple[float, float]] = {
    "vinnytsia oblast": (49.23, 28.48),
    "volyn oblast": (50.75, 25.34),
    "dnipropetrovsk oblast": (48.46, 35.05),
    "donetsk oblast": (48.02, 37.80),
    "zhytomyr oblast": (50.25, 28.66),
    "zakarpattia oblast": (48.62, 22.29),
    "zaporizhzhia oblast": (47.84, 35.14),
    "ivano-frankivsk oblast": (48.92, 24.71),
    "kyiv oblast": (50.45, 30.52),
    "kirovohrad oblast": (48.51, 32.26),
    "luhansk oblast": (48.57, 39.31),
    "lviv oblast": (49.84, 24.03),
    "mykolaiv oblast": (46.98, 31.99),
    "odesa oblast": (46.48, 30.73),
    "poltava oblast": (49.59, 34.55),
    "rivne oblast": (50.62, 26.25),
    "sumy oblast": (50.91, 34.80),
    "ternopil oblast": (49.55, 25.59),
    "kharkiv oblast": (49.99, 36.23),
    "kherson oblast": (46.64, 32.61),
    "khmelnytskyi oblast": (49.42, 26.99),
    "cherkasy oblast": (49.44, 32.06),
    "chernivtsi oblast": (48.29, 25.94),
    "chernihiv oblast": (51.49, 31.29),
    "kyiv": (50.45, 30.52),
    "crimea": (44.95, 34.10),
    "sevastopol": (44.62, 33.53),
}


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class AlertsComUaIngestor(Ingestor):
    name = "alerts.com.ua"
    source = "alerts.com.ua"
    source_site = "https://alerts.com.ua/"
    health_url = STATES_URL

    def __init__(self) -> None:
        super().__init__(15)
        self._last_state_data: dict = {}

    async def fetch(self) -> list[RawEvent]:
        try:
            response = await fetch_changed(STATES_URL, timeout=20)
            if response is None:
                return []
            response.raise_for_status()
            data = response.json()
            self._last_state_data = data
        except Exception as exc:
            logger.warning("alerts.com.ua fetch failed: %s", exc)
            return []

        events: list[RawEvent] = []
        now = datetime.now(timezone.utc)
        for state in data.get("states", []):
            if not state.get("alert"):
                continue
            region_en = canonical_region((state.get("name_en") or state.get("name") or "").strip())
            key = region_en.lower()
            centre = OBLAST_CENTRES.get(key)
            if not centre:
                for name, coords in OBLAST_CENTRES.items():
                    if name in key or key in name:
                        centre = coords
                        break
            centre = centre or RU_REGION_CENTRES.get(region_en)
            if not centre:
                continue
            # `changed` is the source's original publication/change time. It can
            # be weeks old even while `alert` stays true: never replace it with
            # wall-clock time, skip stale state instead of forging fresh alerts.
            stamp = parse_time(state.get("changed"))
            if stamp is None or now - stamp > MAX_ALERT_AGE:
                continue
            label = str(state.get("name") or state.get("name_en") or region_en).strip()
            text = f"Воздушная тревога: {label}"
            events.append(
                RawEvent(
                    event_type=EventType.AIR_RAID_ALERT,
                    subtype=EventSubtype.UNKNOWN,
                    country=Country.UA,
                    external_id=f"acu-alert-{state.get('id')}",
                    region=region_en,
                    lat=centre[0],
                    lon=centre[1],
                    description=text,
                    source=self.source,
                    source_url=self.source_site,
                    confidence=0.9,
                    timestamp=stamp,
                    raw_text=text,
                    metadata={"source_changed": str(state.get("changed") or "")},
                )
            )
        logger.info("alerts.com.ua: %d active alerts", len(events))
        return events

    async def fetch_state(self) -> list[StateMarker]:
        result: list[StateMarker] = []
        now = datetime.now(timezone.utc)
        for state in self._last_state_data.get("states", []):
            if not state.get("alert"):
                continue
            region = canonical_region((state.get("name_en") or state.get("name") or "").strip())
            if not region:
                continue
            stamp = parse_time(state.get("changed"))
            if stamp is None or now - stamp > MAX_ALERT_AGE:
                continue
            result.append(StateMarker(
                source=self.name, geo_key=f"UA|{region}|", threat="uav",
                scope="oblast", region=region, stamp=stamp,
                fade_ttl=90.0,
            ))
        return result
