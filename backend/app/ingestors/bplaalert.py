"""bplaalert.ru public feed page — parsed from server-rendered HTML.

The site has no documented API; its homepage contains a complete `feed-item`
list with kind, region, relative time, source and original message text.
"""

from __future__ import annotations

import hashlib
import html
import logging
import re
from datetime import datetime, timedelta, timezone

from ..nlp.extractor import extract_event
from ..nlp.gazetteer import (
    RU_REGION_CENTRES,
    canonical_region,
    find_all_regions,
    find_district,
    find_named_localities,
    find_place,
)
from ..schemas import Country, EventSubtype, EventType, RawEvent
from .base import Ingestor
from .http import fetch_url

logger = logging.getLogger(__name__)
FEED_URL = "https://bplaalert.ru/"

ITEM_SPLIT = '<div class="feed-item">'
KIND_RE = re.compile(r'feed-kind[^>]*>(.*?)</span>', re.S)
REGION_RE = re.compile(r'feed-region[^>]*>(.*?)</a>', re.S)
TIME_RE = re.compile(r'feed-time[^>]*>(.*?)</span>', re.S)
TEXT_RE = re.compile(r'feed-text">(.*?)</div>', re.S)
SOURCE_RE = re.compile(r'feed-source">(.*?)</div>', re.S)
TAG_RE = re.compile(r"<[^>]+>")
MINUTES_RE = re.compile(r"(\d+)\s*(?:мин|минут)", re.IGNORECASE)
HOURS_RE = re.compile(r"(\d+)\s*(?:ч|час)", re.IGNORECASE)
DAYS_RE = re.compile(r"(\d+)\s*(?:дн|ден|сут)", re.IGNORECASE)
CLOCK_RE = re.compile(r"\b(\d{1,2}):(\d{2})\b")
MSK = timezone(timedelta(hours=3))


def clean(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(TAG_RE.sub(" ", value))).strip()


def parse_age(value: str) -> datetime | None:
    """Resolve the feed's relative/absolutetime to the original UTC moment.

    The feed publishes labels such as "9 ч назад", "15 мин назад" or "12:31".
    Previously only minutes were matched, so every hours-old message got
    timestamp = now and appeared as a fresh event on the map.
    """
    now = datetime.now(timezone.utc)
    lowered = value.lower()
    minute = MINUTES_RE.search(lowered)
    hour = HOURS_RE.search(lowered)
    day = DAYS_RE.search(lowered)
    if day:
        delta = timedelta(days=int(day.group(1)))
    elif hour:
        delta = timedelta(hours=int(hour.group(1)))
    elif minute:
        delta = timedelta(minutes=int(minute.group(1)))
    else:
        clock = CLOCK_RE.search(lowered)
        if not clock:
            return None
        hh, mm = int(clock.group(1)), int(clock.group(2))
        if hh > 23 or mm > 59:
            return None
        local = datetime.now(MSK).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if local > datetime.now(MSK):
            local -= timedelta(days=1)
        delta = now - local.astimezone(timezone.utc)
    return (now - delta).replace(second=0, microsecond=0)


class BplaAlertIngestor(Ingestor):
    name = "bplaalert.ru"
    source = "bplaalert.ru"
    source_site = "https://bplaalert.ru/"
    health_url = FEED_URL

    def __init__(self) -> None:
        super().__init__(25)

    async def fetch(self) -> list[RawEvent]:
        try:
            response = await fetch_url(FEED_URL, timeout=25)
            response.raise_for_status()
            page = response.text
        except Exception as exc:
            logger.warning("bplaalert.ru fetch failed: %s", exc)
            return []

        events: list[RawEvent] = []
        for block in page.split(ITEM_SPLIT)[1:]:
            kind_match = KIND_RE.search(block)
            text_match = TEXT_RE.search(block)
            if not kind_match or not text_match:
                continue
            kind = clean(kind_match.group(1))
            text = clean(text_match.group(1))
            if not text:
                continue
            region_match = REGION_RE.search(block)
            region = canonical_region(clean(region_match.group(1))) if region_match else ""
            time_match = TIME_RE.search(block)
            if not time_match:
                continue
            source_time = clean(time_match.group(1))
            stamp = parse_age(source_time)
            if stamp is None:
                continue
            source_match = SOURCE_RE.search(block)
            sender = clean(source_match.group(1)) if source_match else self.source
            # The HTML feed has no message ids and relative timestamps drift
            # between polls. Derive a stable id from the sender and the text.
            report_digest = hashlib.md5(
                f"{sender}|{text}".encode("utf-8")
            ).hexdigest()[:12]

            cancelling = kind.lower() in {"отбой", "снято"} or "отбой" in text.lower()
            regions = [canonical_region(name) for name in find_all_regions(text)]
            if region and region not in regions:
                # The HTML feed sometimes labels a block with a region that
                # does not appear anywhere in its text (parser glitch or
                # column misalignment). Trusting the text avoids the
                # "Республика Татарстан Опасность по БПЛА" message landing
                # on Республика Крым just because the feed-region field was
                # wrong.
                if regions and region.lower() not in text.lower():
                    region = regions[0]
                    regions.insert(0, region)
                elif not regions:
                    regions.insert(0, region)
            if not regions:
                continue
            region = regions[0]
            centre = RU_REGION_CENTRES.get(region)
            if not centre:
                continue

            parsed = extract_event(
                text,
                source=f"bplaalert.ru:{sender}",
                source_url=FEED_URL,
                default_country=Country.RU,
                timestamp=stamp,
                region_hint=region,
            )
            if cancelling:
                lowered_text = text.lower()
                if any(w in lowered_text for w in ("ракет", "авиац", "каб", "бомб")):
                    cancel_threat = "missile"
                elif any(w in lowered_text for w in ("бпла", "дрон", "uav")):
                    cancel_threat = "uav"
                else:
                    cancel_threat = None
                for name in regions[:3]:
                    coords = RU_REGION_CENTRES.get(name)
                    if not coords:
                        continue
                    events.append(
                        RawEvent(
                            event_type=EventType.AIR_DEFENSE,
                            country=Country.RU,
                            external_id=f"bp-clear-{report_digest}-{name}",
                            region=name,
                            lat=coords[0],
                            lon=coords[1],
                            description=text[:400],
                            source=f"bplaalert.ru:{sender}",
                            source_url=FEED_URL,
                            confidence=0.75,
                            timestamp=stamp,
                            raw_text=text,
                            metadata={
                                "cancellation": True,
                                "no_map": True,
                                "clear_region": True,
                                "cancel_threat": cancel_threat,
                                "source_time": source_time,
                            },
                        )
                    )
                continue
            district = find_district(text, region)
            place = find_place(text)
            localities = find_named_localities(text, region)
            if parsed is None or parsed.lat is None or parsed.lon is None:
                lowered = text.lower()
                is_danger = any(word in lowered for word in ("опасность", "тревог"))
                # A named district/city beats the centre of the oblast from the feed.
                if localities:
                    locality = localities[0][0]
                    coords = (locality.lat, locality.lon)
                    region = canonical_region(locality.region)
                    scope, district_name = "city", locality.district
                elif district:
                    coords = (district.lat, district.lon)
                    region = canonical_region(district.region)
                    scope, district_name = "district", district.name
                elif place:
                    coords = (place.lat, place.lon)
                    region = canonical_region(place.region)
                    scope, district_name = "city", ""
                else:
                    coords, scope, district_name = centre, "district", ""
                metadata = {
                    "fade": "status_timeout" if is_danger else "timeout",
                    "fade_ttl": 90 if is_danger else 30,
                    "chain_type": "uav_district_danger" if is_danger else "",
                    "scope": scope,
                    "source_time": source_time,
                }
                if district_name:
                    metadata["district"] = district_name
                parsed = RawEvent(
                    event_type=EventType.AIR_RAID_ALERT if is_danger else EventType.UAV_SIGHTING,
                    subtype=EventSubtype.UNKNOWN,
                    country=Country.RU,
                    external_id=f"bp-{report_digest}",
                    region=region,
                    lat=coords[0],
                    lon=coords[1],
                    description=text[:400],
                    source=f"bplaalert.ru:{sender}",
                    source_url=FEED_URL,
                    confidence=0.7,
                    timestamp=stamp,
                    raw_text=text,
                    metadata=metadata,
                )
            elif district:
                metadata = dict(parsed.metadata)
                metadata.setdefault("district", district.name)
                metadata["scope"] = "district"
                metadata.setdefault("source_time", source_time)
                parsed.metadata = metadata
            parsed.region = region
            if not parsed.external_id:
                parsed.external_id = f"bp-{report_digest}"
            events.append(parsed)

        logger.info("bplaalert.ru: %d raw events", len(events))
        return events
