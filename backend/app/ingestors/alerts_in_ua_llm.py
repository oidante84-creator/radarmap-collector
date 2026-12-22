"""alerts.in.ua public LLM report — token-free markdown situation feed.

Endpoint: https://alerts.in.ua/llm (public Markdown, no token).
The report is parsed as plain text; every line that mentions a known Ukrainian
locality becomes a real alert event. If the endpoint is unavailable the adapter
simply contributes nothing — no synthetic data is ever generated.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone

from ..nlp.gazetteer import find_place
from ..schemas import Country, EventSubtype, EventType, RawEvent
from .alerts_com_ua import OBLAST_CENTRES
from .base import Ingestor
from .http import fetch_changed

logger = logging.getLogger(__name__)
LLM_URL = "https://alerts.in.ua/llm"

KEYWORDS = ("trivoga", "тривог", "alert", "signal", "air", "тревог", "повітрян", "воздушн")


class AlertsInUaLlmIngestor(Ingestor):
    name = "alerts.in.ua/llm"
    source = "alerts.in.ua"
    source_site = "https://alerts.in.ua/"
    health_url = LLM_URL

    def __init__(self) -> None:
        super().__init__(20)

    async def fetch(self) -> list[RawEvent]:
        try:
            response = await fetch_changed(LLM_URL, headers={"Accept": "text/markdown,text/plain"}, timeout=25)
            if response is None:
                return []
            response.raise_for_status()
            text = response.text
        except Exception as exc:
            logger.warning("alerts.in.ua/llm fetch failed: %s", exc)
            return []

        now = datetime.now(timezone.utc)
        events: list[RawEvent] = []
        seen: set[str] = set()
        for line in text.splitlines():
            line = line.strip().lstrip("-*# ").strip()
            if len(line) < 5 or not any(kw in line.lower() for kw in KEYWORDS):
                continue
            place = find_place(line)
            lat = lon = None
            region = ""
            if place:
                lat, lon, region = place.lat, place.lon, place.region
            else:
                lowered = line.lower()
                for name, centre in OBLAST_CENTRES.items():
                    if name.split()[0] in lowered:
                        lat, lon, region = centre[0], centre[1], name
                        break
            if lat is None or lon is None:
                continue
            key = f"{region}|{line.lower()}"
            if key in seen:
                continue
            seen.add(key)
            events.append(
                RawEvent(
                    event_type=EventType.AIR_RAID_ALERT,
                    subtype=EventSubtype.UNKNOWN,
                    country=Country.UA,
                    external_id=f"ail-{hashlib.md5(key.encode()).hexdigest()[:16]}",
                    region=region,
                    lat=lat,
                    lon=lon,
                    description=line[:400],
                    source=self.source,
                    source_url=self.source_site,
                    confidence=0.8,
                    timestamp=now,
                    raw_text=line,
                )
            )
            if len(events) >= 60:
                break
        logger.info("alerts.in.ua/llm: %d parsed alerts", len(events))
        return events
