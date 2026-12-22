"""Public Telegram channel scraping — real messages, no API key, no Telethon.

Uses the public `https://t.me/s/<channel>` web preview that any browser can open.
Messages are parsed with stdlib regex/HTML helpers, then passed through the OSINT
text extractor. Channels cover both Russian and Ukrainian public sources.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from collections import deque
from datetime import datetime, timezone

from ..nlp.extractor import extract_event
from ..nlp.ocr import available as ocr_available, recognize_url
from ..schemas import Country, EventType, RawEvent
from .base import Ingestor
from .http import fetch_changed

logger = logging.getLogger(__name__)

RU_CHANNELS = (
    "vrv_radar", "locatorru", "lpr1_treugolnik", "dpr_channel",
    "krasnodar_nebo_radar", "radar_volgograd", "radarrussiia", "radar_plus_bpla",
)
UA_CHANNELS = (
    "kpszsu", "monitor_ukr", "eRadarrua", "povitryanatrivogaaa",
    "DeepStateUA", "ukrpravda_news", "suspilnenews", "truexanewsua",
)
CHANNELS = RU_CHANNELS + UA_CHANNELS

MESSAGE_MARKER = '<div class="tgme_widget_message_wrap'
TEXT_RE = re.compile(r'<div class="tgme_widget_message_text[^>]*>(.*?)</div>', re.S)
DATE_RE = re.compile(r'<a class="tgme_widget_message_date"[^>]*href="([^"]+)"[^>]*>.*?<time datetime="([^"]+)"', re.S)
TAG_RE = re.compile(r"<[^>]+>")
_OCR_TIMES: deque = deque()
_OCR_HOUR_LIMIT = 10


def _ocr_slot() -> bool:
    now = time.monotonic()
    while _OCR_TIMES and now - _OCR_TIMES[0] > 3600:
        _OCR_TIMES.popleft()
    if len(_OCR_TIMES) >= _OCR_HOUR_LIMIT:
        return False
    _OCR_TIMES.append(now)
    return True
# Telegram public previews put photos in a CSS background, not an <img> tag.
PHOTO_RE = re.compile(r"background-image:url\('([^']+)'\)", re.S)


def clean_text(raw: str) -> str:
    text = TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_time(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class TelegramWebIngestor(Ingestor):
    name = "telegram_web"
    source = "telegram"
    source_site = "https://t.me/"
    health_url = f"https://t.me/s/{CHANNELS[0]}"

    def __init__(self, channels: tuple[str, ...] = CHANNELS) -> None:
        super().__init__(25)
        self.channels = channels

    async def _fetch_channel(self, channel: str) -> list[RawEvent]:
        try:
            response = await fetch_changed(
                f"https://t.me/s/{channel}",
                headers={"Accept": "text/html"},
                timeout=10,
            )
            if response is None or response.status_code != 200:
                return []
            page = response.text
        except Exception as exc:
            logger.debug("telegram preview %s failed: %s", channel, exc)
            return []

        found: list[RawEvent] = []
        country = Country.RU if channel in RU_CHANNELS else Country.UA
        # Bound OCR work per channel: it is fast on desktop but costly on a
        # phone. Image-only / unparseable posts are the ones that need it.
        ocr_budget = 2
        for block in page.split(MESSAGE_MARKER)[1:]:
            text_match = TEXT_RE.search(block)
            date_match = DATE_RE.search(block)
            if not date_match:
                continue
            text = clean_text(text_match.group(1)) if text_match else ""
            url, stamp = date_match.group(1), date_match.group(2)

            def build(value: str):
                return extract_event(
                    value, source=f"telegram:@{channel}", source_url=url,
                    default_country=country, timestamp=parse_time(stamp),
                )

            event = build(text) if text else None
            photos = [
                ("https:" + value if value.startswith("//") else value)
                for value in PHOTO_RE.findall(block)
                if "telesco.pe" in value
            ]
            ocr_text = ""
            # Only run OCR when the text alone did not yield a confident
            # designation. A global hourly cap protects CPU on phones/PCs.
            needs_ocr = event is None or (
                event.event_type == EventType.OTHER
                and not event.metadata.get("chain_type")
                and not event.region
            )
            if (photos and needs_ocr and ocr_available()
                    and ocr_budget > 0 and _ocr_slot()):
                words: list[str] = []
                for photo in photos[:2]:
                    if ocr_budget <= 0:
                        break
                    ocr_budget -= 1
                    # OCR must never block the async HTTP loop.
                    recognized = (await asyncio.to_thread(recognize_url, photo)).strip()
                    if recognized and recognized not in words:
                        words.append(recognized)
                ocr_text = " ".join(words)
                if ocr_text:
                    event = build(" ".join(part for part in (text, ocr_text) if part))
            if event is None:
                continue
            msg_id = url.rstrip("/").split("/")[-1]
            event.external_id = f"tg-{channel}-{msg_id}"
            if ocr_text:
                event.metadata["ocr_text"] = ocr_text
                event.metadata["image_url"] = photos[0]
            found.append(event)
        return found

    async def fetch(self) -> list[RawEvent]:
        results = await asyncio.gather(
            *(self._fetch_channel(channel) for channel in self.channels),
            return_exceptions=True,
        )
        events: list[RawEvent] = []
        for result in results:
            if isinstance(result, list):
                events.extend(result)
        logger.info("telegram public previews: %d events", len(events))
        # ~320 reports from 16 channels; the old 150 cap silently dropped
        # every Ukrainian channel (they are appended last).
        return events[:600]
