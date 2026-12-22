"""NASA FIRMS public active-fire CSV — real thermal anomalies, no API key.

Endpoint: https://firms.modaps.eosdis.nasa.gov/data/active_fire/modis-c6.1/csv/MODIS_C6_1_Global_24h.csv
"""

from __future__ import annotations

import csv
import io
import logging
from datetime import datetime, timezone

from ..schemas import Country, EventSubtype, EventType, RawEvent
from .base import Ingestor
from .http import fetch_url

logger = logging.getLogger(__name__)
CSV_URL = (
    "https://firms.modaps.eosdis.nasa.gov/data/active_fire/"
    "modis-c6.1/csv/MODIS_C6_1_Global_24h.csv"
)

# Ukraine, the Russian regions involved in the war and immediately adjacent
# countries. Thermal anomalies in East Asia/Central Asia are not conflict data.
BBOX = (14.0, 41.0, 70.0, 75.0)  # lon_min, lat_min, lon_max, lat_max


class NasaFirmsIngestor(Ingestor):
    name = "nasa_firms"
    source = "nasa_firms"
    source_site = "https://firms.modaps.eosdis.nasa.gov/"
    health_url = CSV_URL

    def __init__(self) -> None:
        super().__init__(600)

    async def fetch(self) -> list[RawEvent]:
        try:
            response = await fetch_url(CSV_URL, timeout=60)
            response.raise_for_status()
            text = response.text
        except Exception as exc:
            logger.warning("NASA FIRMS fetch failed: %s", exc)
            return []

        events: list[RawEvent] = []
        try:
            reader = csv.DictReader(io.StringIO(text))
            now = datetime.now(timezone.utc)
            for row in reader:
                try:
                    lat, lon = float(row["latitude"]), float(row["longitude"])
                except (KeyError, TypeError, ValueError):
                    continue
                if not (BBOX[0] <= lon <= BBOX[2] and BBOX[1] <= lat <= BBOX[3]):
                    continue
                try:
                    acq_time = row.get("acq_time", "0000").zfill(4)
                    timestamp = datetime.strptime(
                        f"{row.get('acq_date')} {acq_time}", "%Y-%m-%d %H%M"
                    ).replace(tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    continue
                events.append(
                    RawEvent(
                        event_type=EventType.OTHER,
                        subtype=EventSubtype.UNKNOWN,
                        country=Country.OTHER,
                        external_id=f"firms-{row.get('acq_date')}-{acq_time}-{lat:.3f}-{lon:.3f}",
                        region=f"Термоточка ({row.get('satellite', '?')})",
                        lat=lat,
                        lon=lon,
                        description=f"NASA FIRMS: FRP {row.get('frp', '?')} МВт, уверенность {row.get('confidence', '?')}%",
                        source=self.source,
                        source_url=self.source_site,
                        confidence=0.4,
                        timestamp=timestamp,
                        raw_text=str(row),
                        metadata={
                            "frp": row.get("frp"),
                            "satellite": row.get("satellite"),
                            "fade": "timeout",
                            "fade_ttl": 240,
                        },
                    )
                )
        except Exception as exc:
            logger.warning("NASA FIRMS parse failed: %s", exc)
        logger.info("NASA FIRMS: %d hotspots in region", len(events))
        return events
