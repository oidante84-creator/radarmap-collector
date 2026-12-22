"""Tzeva Adom (Israel) public notifications — an OTHER-country alert source.

Endpoint: https://api.tzevaadom.co.il/notifications (public JSON, no token).
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone

from ..schemas import Country, EventSubtype, EventType, RawEvent
from ..state import StateMarker
from .base import Ingestor
from .http import fetch_changed

logger = logging.getLogger(__name__)
ALERTS_URL = "https://api.tzevaadom.co.il/notifications"

# Hebrew/English names -> approximate centre (schematic marker, not a strike point).
CITIES: dict[str, tuple[float, float]] = {
    "תל אביב": (32.0853, 34.7818), "tel aviv": (32.0853, 34.7818),
    "ירושלים": (31.7683, 35.2137), "jerusalem": (31.7683, 35.2137),
    "חיפה": (32.7940, 34.9896), "haifa": (32.7940, 34.9896),
    "באר שבע": (31.2530, 34.7915), "beersheba": (31.2530, 34.7915),
    "אשדוד": (31.8014, 34.6432), "ashdod": (31.8014, 34.6432),
    "אשקלון": (31.6688, 34.5741), "ashkelon": (31.6688, 34.5741),
    "נתניה": (32.3321, 34.8518), "netanya": (32.3321, 34.8518),
    "רחובות": (31.8968, 34.8162), "rehovot": (31.8968, 34.8162),
    "פתח תקווה": (32.0840, 34.8878), "petah tikva": (32.0840, 34.8878),
    "חולון": (32.0122, 34.7798), "holon": (32.0122, 34.7798),
    "קריית אונו": (32.0525, 34.8455),
    "רמת גן": (32.0705, 34.8248), "ramat gan": (32.0705, 34.8248),
    "בני ברק": (32.0751, 34.8353),
    "אילת": (29.5581, 34.9482), "eilat": (29.5581, 34.9482),
    "צפת": (32.9642, 35.4965), "safed": (32.9642, 35.4965),
    "טבריה": (32.7958, 35.5319), "tiberias": (32.7958, 35.5319),
    "לוד": (31.9275, 34.8965), "lod": (31.9275, 34.8965),
    "רמלה": (31.9270, 34.8625),
    "מודיעין": (31.8917, 35.0078),
    "בית שמש": (31.7503, 34.9789),
    "קרית שמונה": (33.2074, 35.7370),
    "כל הארץ": (31.5, 34.9),
}


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class IsraelAlertsIngestor(Ingestor):
    name = "tzevaadom.co.il"
    source = "tzevaadom.co.il"
    source_site = "https://www.tzevaadom.co.il/"
    health_url = ALERTS_URL

    def __init__(self) -> None:
        super().__init__(20)
        self._last_state_data: list = []

    async def fetch(self) -> list[RawEvent]:
        try:
            response = await fetch_changed(ALERTS_URL, timeout=15)
            if response is None:
                return []
            response.raise_for_status()
            data = response.json()
            self._last_state_data = data if isinstance(data, list) else []
        except Exception as exc:
            logger.warning("tzevaadom fetch failed: %s", exc)
            return []

        events: list[RawEvent] = []
        for alert in self._last_state_data:
            stamp = parse_time(alert.get("date") or alert.get("time"))
            if stamp is None:
                continue
            raw_threat = str(alert.get("threat") or alert.get("title") or "alert")
            # The response order is not stable; derive the id from the alert
            # itself so a reordered payload does not create duplicate messages.
            alert_key = hashlib.md5(
                f"{stamp.isoformat()}|{raw_threat}".encode("utf-8")
            ).hexdigest()[:12]
            cities = alert.get("cities") if isinstance(alert.get("cities"), list) else [alert.get("data")]
            for city in cities[:10]:
                name = str(city or "").strip()
                coords = CITIES.get(name) or CITIES.get(name.lower())
                if not coords:
                    continue
                events.append(RawEvent(
                    event_type=EventType.MISSILE_THREAT,
                    subtype=EventSubtype.CRUISE_MISSILE,
                    country=Country.OTHER,
                    external_id=f"il-{alert_key}-{name}",
                    region=name,
                    lat=coords[0],
                    lon=coords[1],
                    description=f"{name}: {raw_threat}",
                    source=self.source,
                    source_url=self.source_site,
                    confidence=0.85,
                    timestamp=stamp,
                    raw_text=f"{name}: {raw_threat}",
                    metadata={"fade": "timeout", "fade_ttl": 10, "district": name},
                ))
        return events

    async def fetch_state(self) -> list[StateMarker]:
        markers: list[StateMarker] = []
        for alert in self._last_state_data:
            stamp = parse_time(alert.get("date") or alert.get("time"))
            if stamp is None:
                continue
            cities = alert.get("cities") if isinstance(alert.get("cities"), list) else [alert.get("data")]
            for city in cities[:10]:
                name = str(city or "").strip()
                coords = CITIES.get(name) or CITIES.get(name.lower())
                if not coords:
                    continue
                markers.append(StateMarker(
                    source=self.name,
                    geo_key=f"OTHER|{name}|",
                    threat="rocket", scope="district",
                    region=name, district=name,
                    lat=coords[0], lon=coords[1], stamp=stamp,
                    fade_ttl=10.0,
                ))
        return markers
