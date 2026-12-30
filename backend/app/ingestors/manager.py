"""Orchestrates real data adapters, normalizes events, persists and broadcasts."""

from __future__ import annotations

import asyncio
import gc
import os
import logging
from datetime import datetime, timedelta, timezone

from ..config import get_settings
from ..database import SessionLocal
from ..events import event_bus
from ..nlp.classifier import (
    Prediction, available as model_available, canonical_message, predict as model_predict,
    prediction_from_labels, prediction_labels,
)
from ..nlp.gazetteer import find_region
from ..nlp.past_reports import is_past_report
from ..nlp.templates import bump as template_bump, lookup as template_lookup, store as template_store, template_key
from ..models import EventMessageRow
from ..normalization import normalize, report_key
from ..processing import processing_state
from ..repository import EventRepository
from ..schemas import EventFilters, EventStatus, EventType, RawEvent
from .alerts_com_ua import AlertsComUaIngestor
from .alerts_in_ua_llm import AlertsInUaLlmIngestor
from .base import Ingestor
from .bplaalert import BplaAlertIngestor
from .israel_alerts import IsraelAlertsIngestor
from .neptun import NeptunIngestor
from .radar_russia import RadarRussiaIngestor
from .radarmap_ru import RadarMapRuIngestor
from .svo_lbs import SvoLbsIngestor
from .telegram_web import TelegramWebIngestor
from .uavradar import UavRadarIngestor

logger = logging.getLogger(__name__)
settings = get_settings()


def build_ingestors() -> list[Ingestor]:
    """All enabled ingestors are real, token-free public sources."""
    return [
        RadarMapRuIngestor(),
        BplaAlertIngestor(),
        UavRadarIngestor(),
        RadarRussiaIngestor(),
        AlertsComUaIngestor(),
        *([AlertsInUaLlmIngestor()] if settings.alerts_in_ua_llm_enabled else []),
        NeptunIngestor(),
        SvoLbsIngestor(),
        # NASA FIRMS is intentionally disabled: fire hotspots are not part of
        # the Ukraine conflict feed.
        IsraelAlertsIngestor(),
        TelegramWebIngestor(),
    ]


class IngestorManager:
    def __init__(self, ingestors: list[Ingestor] | None = None) -> None:
        self.ingestors = ingestors if ingestors is not None else build_ingestors()
        self._tasks: list[asyncio.Task] = []
        self._running = False
        self._last_snapshot = datetime.min.replace(tzinfo=timezone.utc)
        self._bootstrapped: set[str] = set()
        self._seen_reports: set[str] = set()

    @staticmethod
    def db_report_keys(db) -> set[str]:
        """Identity of every report already stored, including id-less sources."""
        from sqlalchemy import select

        return {
            report_key(
                row.source,
                row.external_id or "",
                row.raw_text or "",
                row.region or "",
                row.country or "",
            )
            for row in db.scalars(select(EventMessageRow)).all()
        }

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        if getattr(get_settings(), "cloud_url", ""):
            self._tasks.append(asyncio.create_task(self._cloud_loop()))
            logger.info("cloud mode enabled: %s", get_settings().cloud_url)
            return
        if os.environ.get("VPN_ENABLED", "false").lower() == "true":
            from pathlib import Path
            from ..vpnctl import start as start_vpn
            # Config failover can try 12 tunnels for seconds each. Never block
            # API startup on it: ingestors retry on their next poll.
            asyncio.create_task(asyncio.to_thread(
                start_vpn, Path.cwd(), os.environ.get("VPN_BINARY")
            ))
        with SessionLocal() as db:
            self._seen_reports = self.db_report_keys(db)
        for ingestor in self.ingestors:
            self._tasks.append(asyncio.create_task(self._run(ingestor)))
        self._tasks.append(asyncio.create_task(self._cleanup_loop()))
        self._tasks.append(asyncio.create_task(self._expire_loop()))
        logger.info("started %d real data ingestors", len(self.ingestors))

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        for ingestor in self.ingestors:
            try:
                await ingestor.close()
            except Exception as exc:
                logger.warning("failed to close %s: %s", ingestor.name, exc)
        logger.info("ingestors stopped")

    async def _run(self, ingestor: Ingestor) -> None:
        await asyncio.sleep(0.15 * self.ingestors.index(ingestor))
        while self._running:
            processing_state.enter()
            processed = 0
            try:
                raw_events = await ingestor.fetch()
                processed = await self._process(raw_events)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("ingestor %s failed: %s", ingestor.name, exc)
            try:
                state_markers = await ingestor.fetch_state()
                with SessionLocal() as db:
                    EventRepository(db).sync_state(ingestor.name, state_markers)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("state snapshot failed for %s: %s", ingestor.name, exc)
            finally:
                processing_state.exit(processed)
                self._bootstrapped.add(ingestor.name)
                if len(self._bootstrapped) >= len(self.ingestors):
                    processing_state.finish_bootstrap()
                await self._publish_snapshot(force=processing_state.bootstrapping is False
                                             and processing_state.active == 0)
            await asyncio.sleep(max(5, ingestor.interval_seconds))

    async def _process(self, raw_events: list[RawEvent]) -> int:
        if not raw_events:
            return 0
        stored = 0
        to_publish: list = []
        with SessionLocal() as db:
            repo = EventRepository(db)
            for raw in raw_events:
                # Cancellation reports have no coordinates; give them a place
                # from the text so the ledger can attach them to the right chain.
                if raw.metadata.get("cancellation") and (raw.lat is None or raw.lon is None):
                    located = find_region(raw.raw_text)
                    if located:
                        raw.lat, raw.lon, raw.region = located[1], located[2], located[0]
                    elif raw.metadata.get("cancel_all"):
                        raw.lat, raw.lon = 0.0, 0.0
                text = raw.raw_text or raw.description or ""
                if text.lstrip().startswith("{") or "'changed':" in text or '"changed":' in text:
                    # Machine/JSON dict reprs are not source messages: never
                    # draw them or teach the template cache/LLM on them.
                    raw.metadata["informational"] = True
                    raw.metadata["no_map"] = True
                if not raw.metadata.get("informational") and is_past_report(text):
                    raw.metadata["informational"] = True
                    raw.metadata["no_map"] = True
                # Optional small classifier: stores probabilities and a fixed
                # canonical template in metadata. It never replaces raw_text
                # and never draws on the map. Automatic decisions are opt-in.
                # Reuse a learned slot-template first. Regions and territories
                # are still extracted from the ORIGINAL text upstream, so a
                # cached classifier label never removes a map designation.
                key = template_key(text)
                cached = template_lookup(key)
                if cached is not None:
                    prediction = prediction_from_labels(cached)
                elif (
                    raw.event_type != EventType.OTHER
                    or raw.metadata.get("chain_type")
                    or raw.metadata.get("informational")
                ):
                    # The deterministic parser already classified this shape.
                    informational = bool(raw.metadata.get("informational"))
                    cancellation = bool(raw.metadata.get("cancellation"))
                    prediction = Prediction(
                        kind=raw.event_type.value,
                        kind_scores={raw.event_type.value: 0.99},
                        informational=informational,
                        informational_score=1.0 if informational else 0.0,
                        cancellation=cancellation,
                        cancellation_score=1.0 if cancellation else 0.0,
                        country=raw.country.value,
                        country_score=1.0,
                    )
                    template_store(key, text, prediction_labels(prediction), 0.99, raw.source)
                    template_bump("deterministic")
                elif model_available():
                    prediction = model_predict(text)
                    if prediction is not None:
                        template_store(
                            key, text, prediction_labels(prediction),
                            max(prediction.kind_scores.values(), default=0.0), raw.source,
                        )
                    template_bump("model_calls")
                else:
                    prediction = None
                if prediction is not None:
                    raw.metadata["nlp"] = prediction.as_metadata()
                    language = "uk" if any(
                        letter in text for letter in "іїєґІЇЄҐ"
                    ) else "ru"
                    raw.metadata["canonical"] = canonical_message(
                        prediction.kind,
                        prediction.country,
                        raw.region or "",
                        language,
                        prediction.cancellation,
                    )
                    if (
                        os.environ.get("NLP_MODEL_DECISIONS", "false").lower() == "true"
                        and prediction.informational
                        and raw.metadata.get("map_layer") != "lbs"
                        and not (raw.geometry and raw.geometry.type == "LineString")
                        and not raw.metadata.get("informational")
                        and not raw.metadata.get("cancellation")
                        # The deterministic extractor already found an
                        # explicit alert: never hide it on a model hint.
                        and raw.event_type == EventType.OTHER
                        and not raw.metadata.get("chain_type")
                    ):
                        raw.metadata["informational"] = True
                        raw.metadata["no_map"] = True
                try:
                    event = normalize(raw)
                except Exception as exc:
                    logger.debug("skipping report: %s", exc)
                    continue
                key = report_key(
                    event.source,
                    event.external_id,
                    event.raw_text or event.description,
                    event.region,
                    event.country.value,
                )
                # Skip reports already loaded — including ones without an
                # external_id (all-clear and HTML feed messages).
                if key in self._seen_reports:
                    continue
                result, _ = repo.upsert(event)
                self._seen_reports.add(key)
                stored += 1
                # Only a genuinely new source message makes the corresponding
                # marker/area blink. Initial bootstrap data is not "new".
                if (
                    repo.last_message_created
                    and result is not None
                    and result.status == EventStatus.ACTIVE
                    and not processing_state.bootstrapping
                ):
                    to_publish.append(result)
            # Commit BEFORE broadcasting: a concurrent snapshot must not
            # publish a view that is missing the events we just created.
            db.commit()
        for created_event in to_publish:
            await event_bus.publish(created_event, created=True)
        logger.info("stored %d events from %d reports", stored, len(raw_events))
        return stored

    async def _publish_snapshot(self, force: bool = False) -> None:
        """Push the complete current situation, never a stream of historical events."""
        now = datetime.now(timezone.utc)
        if not force and (now - self._last_snapshot).total_seconds() < 60:
            return
        self._last_snapshot = now
        try:
            with SessionLocal() as db:
                events = EventRepository(db).list(
                    EventFilters(
                        since=now - timedelta(hours=24),
                        limit=5000, include_feed=True,
                    )
                )
            await event_bus.publish_snapshot(
                events, processing=processing_state.to_dict()["processing"],
                compact=True, force=force,
            )
        except Exception as exc:
            logger.warning("snapshot publish failed: %s", exc)

    async def _cloud_loop(self) -> None:
        from ..cloud import cloud_failed, sync_once
        while self._running:
            try:
                await sync_once()
            except Exception as exc:
                cloud_failed(str(exc))
                logger.warning("cloud sync failed: %s", exc)
            await asyncio.sleep(10)

    async def _cleanup_loop(self) -> None:
        gc_hour = 0
        while self._running:
            await asyncio.sleep(600)
            gc_hour += 1
            if gc_hour >= 6:
                gc_hour = 0
                gc.collect()
            try:
                with SessionLocal() as db:
                    repository = EventRepository(db)
                    removed = repository.prune_older_than(24)
                    inactive = repository.prune_inactive(24 * 60)
                if any(removed.values()) or inactive:
                    logger.info("cleanup: older-than-24h=%s, inactive=%d", removed, inactive)
            except Exception as exc:
                logger.warning("cleanup failed: %s", exc)

    async def _expire_loop(self) -> None:
        while self._running:
            await asyncio.sleep(15)
            try:
                with SessionLocal() as db:
                    repository = EventRepository(db)
                    faded = repository.expire_stale()
                    reconciled = repository.reconcile_stale_cancels()
                    repository.prune_state()
                if faded or reconciled:
                    await self._publish_snapshot(force=True)
            except Exception as exc:
                logger.warning("expire loop failed: %s", exc)

    def sources_info(self) -> list[dict]:
        if getattr(get_settings(), "cloud_url", ""):
            from ..cloud import cloud_index
            return cloud_index().get("sources") or []
        return [ingestor.describe() for ingestor in self.ingestors]
