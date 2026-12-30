"""Event repository with a per-source message ledger and chain state recomputation.

Every source report is stored separately (`event_messages`). The displayed event
is rebuilt from all reports in the chain: a chain stays active while at least one
source still has an uncancelled report, and timeout fade uses the newest confirmation.
"""

from __future__ import annotations

import hashlib
import math
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .config import get_settings
from .lifetime import ttl_minutes
from .models import EventMessageRow, EventRow, StateRow, StateSourceRow
from .nlp.gazetteer import RU_REGION_CENTRES
from .normalization import haversine_km, report_key, to_utc
from .schemas import Country, Event, EventFilters, EventStatus, EventSubtype, EventType, Stats
from .state import StateMarker

settings = get_settings()
FADE_MINUTES = 30


def _region_key(value: str) -> str:
    text = (value or "").lower().strip()
    for suffix in (" область", " край", " республика", " обл.", " г."):
        if text.endswith(suffix):
            return text[: -len(suffix)]
    return text


def _normalized_text(value: str) -> str:
    return " ".join((value or "").split()).lower()


def _text_family(value: str) -> set[str]:
    text = (value or "").lower()
    families: set[str] = set()
    if any(word in text for word in ("ракет", "авиац", "каб", "бомб", "missile")):
        families.add("missile")
    if any(word in text for word in ("бпла", "дрон", "uav", "уав", "тревог", "тривог")):
        families.add("uav")
    return families


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _message_key(event_id: str, event: Event) -> str:
    """Identity of one report inside one chain, stable across processes."""
    basis = report_key(
        event.source,
        event.external_id,
        event.raw_text or event.description,
        event.region,
        event.country.value,
    )
    return hashlib.sha256(f"{event_id}|{basis}".encode("utf-8")).hexdigest()


def _row_to_event(row: EventRow) -> Event:
    return Event(
        id=row.id,
        external_id=row.external_id or "",
        status=row.status or "active",
        chain_type=row.chain_type or "",
        scope=row.scope or "",
        opacity=row.opacity if row.opacity is not None else 1.0,
        expires_at=_aware(row.expires_at) if row.expires_at else None,
        title=row.title,
        event_type=row.event_type,
        subtype=row.subtype,
        country=row.country,
        region=row.region,
        lat=row.lat,
        lon=row.lon,
        geometry=row.geometry,
        description=row.description,
        source=row.source,
        source_url=row.source_url,
        confidence=row.confidence,
        timestamp=_aware(row.timestamp),
        raw_text=row.raw_text,
        metadata=row.metadata_ or {},
        created_at=_aware(row.created_at),
        updated_at=_aware(row.updated_at),
    )


STATE_LABELS = {
    "rocket": "Ракетная опасность",
    "cab": "УАБ",
    "uav": "Опасность по БПЛА",
    "bpla": "Фиксация БПЛА",
    "attention": "Внимание по БПЛА",
    "balloon": "МВШ",
    "air_defense": "Работа ПВО",
    "artillery": "Артобстрел",
}


class EventRepository:
    def __init__(self, db: Session):
        self.db = db
        # True when the last ingest actually stored a new source report.
        self.last_message_created = False

    # ------------------------------------------------------------------ ingest
    def upsert(self, event: Event) -> tuple[Event, bool]:
        """Backward-compatible entry point used by tests and the manager."""
        return self.ingest(event)

    def ingest(self, event: Event) -> tuple[Event | None, bool]:
        self.last_message_created = False
        ts = to_utc(event.timestamp)
        phase = "cancel" if event.metadata.get("cancellation") else (
            "repeat" if event.metadata.get("chain_phase") == "repeat" else "start"
        )
        chain_type = str(event.metadata.get("chain_type") or "")
        now = datetime.now(timezone.utc)

        is_feed_only = bool(
            event.metadata.get("informational") or event.metadata.get("feed_only")
        )
        if phase == "start" and not is_feed_only and self._text_was_cancelled(
            event.raw_text or event.description or "",
            event.region or "",
            event.country.value,
            ts,
        ):
            # A source re-posted an alert that was already cancelled (the
            # bplaalert feed keeps publishing old "ракетная опасность" items).
            self.last_message_created = False
            return None, False

        if phase == "cancel":
            targets = self._cancellation_targets(event)
            updated: Event | None = None
            for target in targets:
                self._add_message(target.id, event, ts, phase, chain_type)
                updated = self._recompute(target.id)
            # An all-clear is also a source message: keep its full wording in
            # the feed as a separate informational row (never drawn on map).
            if not event.metadata.get("feed_only_cancel"):
                import uuid

                feed_clear = event.model_copy(deep=True)
                feed_clear.id = str(uuid.uuid4())
                feed_clear.external_id = "clear-" + (
                    event.external_id or feed_clear.id[:8]
                )
                feed_clear.event_type = EventType.OTHER
                feed_clear.subtype = EventSubtype.UNKNOWN
                # Archived but still returned by include_inactive=True, so the
                # feed shows the full all-clear wording while the map stays clean.
                feed_clear.status = EventStatus.FADED
                feed_clear.opacity = 0.0
                feed_clear.expires_at = now
                feed_clear.metadata = dict(event.metadata)
                feed_clear.metadata.update({
                    "informational": True,
                    "no_map": True,
                    "clear_region": True,
                    "feed_only_cancel": True,
                    "cancellation": False,
                })
                saved_feed, _ = self.ingest(feed_clear)
                if saved_feed is not None:
                    row = self.db.get(EventRow, saved_feed.id)
                    if row is not None:
                        row.status = EventStatus.FADED
                        row.opacity = 0.0
            self.db.commit()
            return updated, False

        key = "|".join(event.dedup_key)
        window = timedelta(seconds=settings.dedup_window_seconds)
        query = select(EventRow).where(
            EventRow.status.in_([EventStatus.ACTIVE.value, EventStatus.FADED.value]),
            EventRow.country == event.country.value,
        )
        if chain_type:
            query = query.where(EventRow.chain_type == chain_type)
        else:
            query = query.where(EventRow.dedup_key == key)
        query = query.where(
            EventRow.timestamp >= ts - window,
            EventRow.timestamp <= ts + window,
        )
        candidates = self.db.scalars(query).all()

        match: EventRow | None = None
        for row in candidates:
            if event.lat is not None and event.lon is not None and row.lat is not None and row.lon is not None:
                if haversine_km(event.lat, event.lon, row.lat, row.lon) > settings.dedup_distance_km:
                    continue
            match = row
            break

        created = match is None
        if match is not None and (
            event.metadata.get("informational") or event.metadata.get("feed_only")
        ) and not (match.metadata_ or {}).get("informational"):
            # An informational publication must never remove an already active
            # threat marker/area shading by flipping the chain to feed-only.
            # Only a chain that was itself feed-only stays feed-only.
            pass
        if match is None:
            match = EventRow(
                id=event.id,
                external_id=event.external_id,
                status=EventStatus.ACTIVE.value,
                chain_type=chain_type,
                scope=event.scope,
                opacity=1.0,
                expires_at=event.expires_at,
                title=event.title,
                event_type=event.event_type.value,
                subtype=event.subtype.value,
                country=event.country.value,
                region=event.region,
                lat=event.lat,
                lon=event.lon,
                geometry=event.geometry.model_dump() if event.geometry else None,
                description=event.description,
                source=event.source,
                source_url=event.source_url,
                confidence=event.confidence,
                timestamp=ts,
                raw_text=event.raw_text,
                metadata_={**event.metadata, "_created": True},
                dedup_key=key,
                sighting_count=0,
                created_at=now,
                updated_at=now,
            )
            self.db.add(match)
            self.db.flush()

        positions = event.metadata.get("positions")
        if positions and match.metadata_:
            trail = list(match.metadata_.get("positions") or [])
            for point in positions:
                if point not in trail:
                    trail.append(point)
            match.metadata_["positions"] = trail[-20:]
        self._add_message(match.id, event, ts, phase, chain_type)
        result = self._recompute(match.id)
        self.db.commit()
        return result, created

    def _add_message(
        self,
        event_id: str,
        event: Event,
        ts: datetime,
        phase: str,
        chain_type: str,
    ) -> None:
        """Store a source report once; a revised report updates it in place.

        Sources do not always provide an ``external_id`` (all-clear reports and
        HTML feeds are common examples). Fall back to the message text together
        with its geozone so a re-parsed payload cannot duplicate old messages in
        the chain history.
        """
        text = (event.raw_text or event.description or "").strip()
        normalized_text = " ".join(text.split()).lower()
        query = select(EventMessageRow).where(
            EventMessageRow.event_id == event_id,
            EventMessageRow.source == event.source,
        )
        existing: EventMessageRow | None = None
        if event.external_id:
            existing = self.db.scalar(
                query.where(EventMessageRow.external_id == event.external_id)
            )
        if existing is None and normalized_text:
            for row in self.db.scalars(query).all():
                row_text = " ".join((row.raw_text or "").split()).lower()
                if row_text != normalized_text:
                    continue
                if (row.region or "") != (event.region or ""):
                    continue
                if row.country and row.country != event.country.value:
                    continue
                existing = row
                break

        if existing is not None:
            revised = existing.raw_text != text
            if revised:
                existing.raw_text = text
                # A genuinely revised report is the source's latest word.
                existing.timestamp = ts
            existing.phase = phase
            if chain_type:
                existing.chain_type = chain_type
            existing.region = event.region or existing.region
            if event.lat is not None and event.lon is not None:
                existing.lat, existing.lon = event.lat, event.lon
            self.db.flush()
            return

        key = _message_key(event_id, event)
        try:
            # The savepoint keeps the session usable if another ingestor
            # process inserts the same report between our SELECT and INSERT.
            with self.db.begin_nested():
                self.db.add(
                    EventMessageRow(
                        event_id=event_id,
                        source=event.source,
                        external_id=event.external_id,
                        message_key=key,
                        timestamp=ts,
                        phase=phase,
                        raw_text=text,
                        country=event.country.value,
                        region=event.region,
                        chain_type=chain_type,
                        lat=event.lat,
                        lon=event.lon,
                    )
                )
        except IntegrityError:
            return
        self.last_message_created = True

    def _text_was_cancelled(
        self, text: str, region: str, country: str, ts: datetime
    ) -> bool:
        """True when the same alert text was already started and then cancelled.

        Cancellations land on the chain that was active at the time, while a
        later repost from another source creates a brand-new chain. Matching
        by text + region + threat family makes the old all-clear win again.
        """
        normalized = _normalized_text(text)
        families = _text_family(normalized)
        region_key = _region_key(region)
        if not normalized or not families or not region_key:
            return False
        since = _aware(ts) - timedelta(hours=24)
        prior_starts = self.db.scalars(
            select(EventMessageRow)
            .where(EventMessageRow.phase == "start")
            .where(EventMessageRow.timestamp >= since)
            .where(EventMessageRow.timestamp < ts)
            .where(EventMessageRow.country == country)
        ).all()
        def similar(left: str, right: str) -> bool:
            a = {w for w in _normalized_text(left).split() if len(w) > 3}
            b = {w for w in right.split() if len(w) > 3}
            if not a or not b:
                return False
            return len(a & b) / len(a | b) >= 0.75

        for start in prior_starts:
            start_text = _normalized_text(start.raw_text or "")
            if start_text != normalized and not similar(start_text, normalized):
                continue
            if _region_key(start.region or "") != region_key:
                continue
            if not (_text_family(start.raw_text or "") & families):
                continue
            cancels = self.db.scalars(
                select(EventMessageRow)
                .where(EventMessageRow.phase == "cancel")
                .where(EventMessageRow.timestamp > start.timestamp)
                .where(EventMessageRow.timestamp <= ts)
                .where(EventMessageRow.country == country)
            ).all()
            for cancel in cancels:
                key = _region_key(cancel.region or "")
                if key and key != region_key:
                    continue
                if _text_family(cancel.raw_text or "") & families:
                    return True
        return False

    def _recompute(self, event_id: str) -> Event:
        row = self.db.get(EventRow, event_id)
        messages = self.db.scalars(
            select(EventMessageRow)
            .where(EventMessageRow.event_id == event_id)
            .order_by(EventMessageRow.timestamp, EventMessageRow.id)
        ).all()
        if not messages or row is None:
            return _row_to_event(row) if row else None  # type: ignore[return-value]

        latest_by_source: dict[str, EventMessageRow] = {}
        for message in messages:
            previous = latest_by_source.get(message.source)
            if previous is None or (message.timestamp, message.id) >= (previous.timestamp, previous.id):
                latest_by_source[message.source] = message

        active_messages = [message for message in messages if message.phase != "cancel"]
        active_sources = [
            source for source, message in latest_by_source.items() if message.phase != "cancel"
        ]
        displayed = max(
            active_messages or messages,
            key=lambda message: (message.timestamp, message.id),
        )

        metadata_before = dict(row.metadata_ or {})
        fade = metadata_before.get("fade")
        if fade is None:
            fade = "timeout" if row.event_type in (
                EventType.UAV_SIGHTING.value, EventType.AIR_DEFENSE.value
            ) else "explicit"
        status = EventStatus.ACTIVE
        expires_at: datetime | None = None
        opacity = 1.0
        now = datetime.now(timezone.utc)

        ttl = ttl_minutes(
            row.event_type, row.subtype or "", str(metadata_before.get("chain_type") or ""),
            row.confidence, row.source, metadata_before, metadata_before.get("fade_ttl"),
            row.raw_text or "",
        )
        source_names = list(latest_by_source)
        # A chain where the starter went silent for >= STALE_START_MIN minutes
        # while a *different* source sent an all-clear AFTER that starter is
        # effectively cancelled. Without this rule a stale starter (e.g.
        # radar-map.ru, whose cancel landed in a different chain due to the
        # old dedup_key bug) kept cancelled missiles red on the map for 6h.
        STALE_START_MIN = 15
        overridden_starters: set[str] = set()
        for source in active_sources:
            source_last = _aware(latest_by_source[source].timestamp)
            if (now - source_last).total_seconds() < STALE_START_MIN * 60:
                continue
            cancels_after = [
                _aware(m.timestamp) for s, m in latest_by_source.items()
                if s != source and m.phase == "cancel" and _aware(m.timestamp) > source_last
            ]
            if cancels_after:
                overridden_starters.add(source)
        effective_active = [s for s in active_sources if s not in overridden_starters]

        if metadata_before.get("feed_only") or metadata_before.get("informational"):
            # Informational source messages live in the feed only; they never
            # draw on the map and must not be faded by alert TTLs.
            status = EventStatus.ACTIVE
            expires_at = None
            opacity = 1.0
        elif ttl <= 0:
            # Permanent map layers (ЛБС / front line) never fade by TTL: they
            # are refreshed from the source geometry, not from message age.
            status = EventStatus.ACTIVE
            expires_at = None
            opacity = 1.0
        elif not effective_active:
            status = EventStatus.CANCELLED
        else:
            last_active = _aware(max(
                (message.timestamp for message in active_messages), default=displayed.timestamp
            ))
            expires_at = last_active + timedelta(minutes=ttl)
            age_minutes = (now - last_active).total_seconds() / 60
            if age_minutes >= ttl:
                status = EventStatus.FADED
            elif age_minutes >= ttl - 1:
                opacity = 0.1
            elif age_minutes >= ttl / 2:
                opacity = 0.5

        row.status = status.value
        row.expires_at = expires_at
        row.opacity = opacity
        row.raw_text = displayed.raw_text
        row.description = displayed.raw_text[:400]
        # The feed must show when the situation was first reported, not the
        # time of the last confirmation joined to this chain.
        first_report = min(active_messages or messages, key=lambda m: _aware(m.timestamp))
        row.timestamp = _aware(first_report.timestamp)
        row.source = displayed.source
        row.region = displayed.region or row.region
        if displayed.lat is not None and displayed.lon is not None:
            row.lat, row.lon = displayed.lat, displayed.lon
        row.sighting_count = len(messages)
        row.confidence = min(1.0, max(row.confidence, 0.7) + 0.1 * max(0, len(latest_by_source) - 1))
        row.updated_at = now
        metadata = dict(row.metadata_ or {})
        metadata.update({
            "fade": fade,
            "fade_ttl": ttl,
            "sources": sorted(latest_by_source),
            "external_ids": [message.external_id for message in messages if message.external_id],
            "history": [
                {
                    "source": message.source,
                    "timestamp": _aware(message.timestamp).isoformat(),
                    "text": message.raw_text,
                    "phase": message.phase,
                }
                for message in messages
            ],
            "sighting_count": len(messages),
            "latest_source": displayed.source,
        })
        metadata.pop("_created", None)
        row.metadata_ = metadata
        self.db.flush()
        return _row_to_event(row)

    def _cancellation_targets(self, event: Event) -> list[EventRow]:
        query = select(EventRow).where(EventRow.status == EventStatus.ACTIVE.value)
        if event.country:
            query = query.where(EventRow.country == event.country.value)
        cancel_threat = event.metadata.get("cancel_threat")
        if cancel_threat == "missile":
            # The old `dedup_key LIKE 'missile|%'` filter missed events whose
            # subtype was `unknown` — their threat_category was "other", so a
            # missile cancellation silently skipped them and the marker stayed
            # up until TTL (up to 6 h). Filter by event_type/chain_type instead.
            query = query.where(or_(
                EventRow.event_type == EventType.MISSILE_THREAT.value,
                EventRow.chain_type == "rocket_danger",
                EventRow.subtype.in_(["cruise_missile", "ballistic", "kab"]),
                EventRow.dedup_key.startswith("missile|"),
            ))
        elif cancel_threat == "maritime":
            query = query.where(or_(
                EventRow.event_type == EventType.MARITIME.value,
                EventRow.subtype == EventSubtype.BEK.value,
                EventRow.chain_type == "bek_fix",
            ))
        elif cancel_threat == "uav":
            query = query.where(or_(
                EventRow.event_type.in_([
                    EventType.UAV_SIGHTING.value,
                    EventType.AIR_RAID_ALERT.value,
                    EventType.MARITIME.value,
                ]),
                EventRow.chain_type.in_([
                    "uav_district_danger",
                    "uav_area_alert",
                    "attention_area",
                    "attention_icon",
                    "bek_fix",
                ]),
                EventRow.subtype.in_(["fpv", "shahed", "bek"]),
                EventRow.dedup_key.startswith("uav|"),
            ))
        if not event.metadata.get("cancel_all"):
            if not event.region:
                if not cancel_threat:
                    return []
            else:
                query = query.where(EventRow.region.ilike(f"%{event.region}%"))
        return list(self.db.scalars(query).all())

    # ------------------------------------------------------------ map state
    def sync_state(self, source: str, markers: list[StateMarker]) -> None:
        """Replace a source's rendered-map layer with its latest snapshot."""
        now = datetime.now(timezone.utc)
        deduped: dict[str, StateMarker] = {}
        priority = {"rocket": 5, "cab": 4, "artillery": 4, "uav": 3, "balloon": 3,
                    "attention": 2, "air_defense": 1}
        for marker in markers:
            current = deduped.get(marker.geo_key)
            if current is None or priority.get(marker.threat, 0) > priority.get(current.threat, 0):
                deduped[marker.geo_key] = marker
        markers = list(deduped.values())
        keys = set(deduped)
        existing = self.db.scalars(
            select(StateRow).where(StateRow.source == source)
        ).all()
        for row in existing:
            if row.geo_key not in keys:
                self.db.delete(row)
        for marker in markers:
            row = self.db.get(StateRow, (source, marker.geo_key))
            is_new = row is None
            if row is None:
                row = StateRow(source=source, geo_key=marker.geo_key)
                self.db.add(row)
            row.threat = marker.threat
            row.scope = marker.scope
            parts = marker.geo_key.split("|")
            row.region = parts[1] if len(parts) > 1 else ""
            row.district = parts[2] if len(parts) > 2 else ""
            row.lat, row.lon = marker.lat, marker.lon
            row.confidence = marker.confidence
            row.label = marker.label
            row.fade_ttl = marker.fade_ttl
            row.fade_tau = marker.fade_tau
            row.base_opacity = marker.base_opacity
            # Keep the source's original time for an existing marker. Using
            # wall-clock time on every poll made the feed time change in a
            # cycle even though the source had published nothing new.
            if marker.stamp is not None:
                row.stamp = to_utc(marker.stamp)
            elif is_new:
                row.stamp = now
        feed = self.db.get(StateSourceRow, source)
        if feed is None:
            feed = StateSourceRow(source=source)
            self.db.add(feed)
        feed.cleared = sorted({row.geo_key for row in existing} - keys)
        feed.last_poll = now
        feed.markers = len(markers)
        self.db.commit()

    def _state_events(self) -> list[Event]:
        now_utc = datetime.now(timezone.utc)
        rows = self.db.scalars(select(StateRow)).all()

        # State rows mirror the source's own published map: sync_state()
        # removes a row as soon as the source stops reporting it. Our own
        # all-clear messages must therefore never hide these marks — doing so
        # erased areas that radar-map.ru still showed for hours.
        grouped: dict[tuple[str, str, str, str], list[StateRow]] = {}
        for row in rows:
            country, region, district = row.geo_key.split("|")
            grouped.setdefault((country, region, district, row.threat), []).append(row)

        priority = {"rocket": 5, "cab": 4, "artillery": 4, "uav": 3, "balloon": 2, "attention": 2, "air_defense": 1}
        by_zone: dict[tuple[str, str, str], StateRow] = {}
        for key, group in grouped.items():
            zone = key[:3]
            current = by_zone.get(zone)
            if current is None or priority.get(key[3], 0) > priority.get(current.threat, 0):
                by_zone[zone] = max(group, key=lambda item: item.stamp)

        events: list[Event] = []
        for (country, region, district), row in by_zone.items():
            lat, lon = row.lat, row.lon
            if lat is None or lon is None:
                centre = RU_REGION_CENTRES.get(region)
                if not centre:
                    continue
                lat, lon = centre
            group = grouped[(country, region, district, row.threat)]
            sources = sorted({item.source for item in group})
            # State rows are a mirror of the source's own map. sync_state()
            # removes rows that the source no longer reports, so whatever
            # is present here is still drawn on radar-map.ru / alerts.com.ua /
            # neptun.in.ua. Applying our own fade hid Брянская/Орловская for
            # 8+ hours while the source kept them on its own map.
            threat = row.threat
            base = row.base_opacity or 1.0
            # A state marker is only current while its original source
            # timestamp is inside the source's own TTL (same rule for all
            # countries/sources; never forge freshness from wall-clock time).
            ttl = float(row.fade_ttl or 0)
            age = (now_utc - _aware(row.stamp)).total_seconds() / 60
            if ttl > 0 and age >= ttl:
                continue
            if threat == "balloon":
                # Balloon/MВШ reports usually have no explicit all-clear. Fade
                # them smoothly from the source timestamp: full strength for
                # the first half of the source TTL, linear fade over the rest.
                ttl = float(row.fade_ttl or 120)
                hold = ttl * 0.5
                decay = 1.0 if age <= hold else max(0.0, 1 - (age - hold) / max(1.0, ttl - hold))
                opacity = round(min(1.0, max(0.0, base * decay)), 3)
            else:
                opacity = round(min(1.0, max(0.0, base)), 3)
            # District-scope UAV layers (e.g. individual neptun tracks) are
            # UAV fixations, not oblast-wide air-raid danger; identical rule
            # for every country and source.
            local_uav = threat == "uav" and (row.scope == "district" or bool(district))
            event_type = (
                EventType.UAV_SIGHTING if local_uav else
                EventType.MISSILE_THREAT if threat == "rocket" else
                EventType.STRIKE if threat in {"cab", "artillery"} else
                EventType.AIR_RAID_ALERT if threat in {"uav", "attention"} else
                EventType.OTHER if threat == "balloon" else
                EventType.AIR_DEFENSE
            )
            subtype = (
                EventSubtype.KAB if threat == "cab" else
                EventSubtype.ARTILLERY if threat == "artillery" else
                EventSubtype.CRUISE_MISSILE if threat == "rocket" else
                EventSubtype.BALLOON if threat == "balloon" else EventSubtype.UNKNOWN
            )
            label = STATE_LABELS.get("bpla" if local_uav else threat, threat.replace("_", " ").title())
            place = f"{region}" + (f", {district}" if district else "")
            human_text = row.label or f"{label} · {place}"
            # Source state layers (neptun.in.ua) carry a radar point that can
            # sit tens of km from the named place. Snap state markers to the
            # exact settlement named in `district`, like ordinary fixations.
            if district:
                from .normalization import _exact_locality
                exact = _exact_locality(district, region, Country(country), (lat, lon))
                if exact is not None and haversine_km(lat, lon, exact.lat, exact.lon) > 2:
                    lat, lon = float(exact.lat), float(exact.lon)
            events.append(Event(
                # Threat is part of the identity: a uav -> rocket upgrade is a
                # new marker on the map and must blink as such.
                id=f"state-{country}-{region}-{district}-{threat}",
                status=EventStatus.ACTIVE,
                scope=row.scope,
                opacity=opacity,
                region=region,
                lat=lat,
                lon=lon,
                event_type=event_type,
                subtype=subtype,
                country=Country(country),
                title=f"{label} — {region}",
                description=human_text,
                source=",".join(sources),
                confidence=min(1.0, 0.6 + 0.1 * len(sources)),
                timestamp=_aware(row.stamp),
                # State rows are synthesized on every read; keep their derived
                # timestamps stable instead of using datetime.now() defaults.
                created_at=_aware(row.stamp),
                updated_at=_aware(row.stamp),
                raw_text=human_text,
                metadata={
                    "sources": sources,
                    "map_state": True,
                    "threat": "bpla" if local_uav else threat,
                    "state_scope": row.scope,
                    "district": district,
                    "history": [],
                },
            ))
        return events

    # ------------------------------------------------------------------- reads
    def get(self, event_id: str) -> Event | None:
        row = self.db.get(EventRow, event_id)
        return _row_to_event(row) if row else None

    def list(self, filters: EventFilters) -> list[Event]:
        if filters.include_inactive:
            q = select(EventRow).where(
                EventRow.status.in_([
                    EventStatus.ACTIVE.value,
                    EventStatus.FADED.value,
                    EventStatus.CANCELLED.value,
                ])
            )
        else:
            statuses = (
                [EventStatus.ACTIVE.value, EventStatus.FADED.value]
                if filters.include_feed else [filters.status.value]
            )
            q = select(EventRow).where(EventRow.status.in_(statuses))
        if not filters.include_inactive:
            # Only still-relevant events enter the live cache/API/WebSocket:
            # never faded, zero-opacity or past their fade TTL. Informational
            # feed-only messages are checked in Python via is_relevant().
            if filters.include_feed:
                q = q.where(EventRow.status.in_([
                    EventStatus.ACTIVE.value, EventStatus.FADED.value,
                ]))
            else:
                q = q.where(or_(
                    EventRow.expires_at.is_(None),
                    EventRow.expires_at > datetime.now(timezone.utc),
                ))
                q = q.where(EventRow.opacity > 0)
        if filters.status == EventStatus.ACTIVE:
            hours = 24 if filters.include_feed else settings.max_active_age_hours
            cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
            q = q.where(EventRow.timestamp >= cutoff)
        if filters.event_type:
            q = q.where(EventRow.event_type == filters.event_type.value)
        if filters.subtype:
            q = q.where(EventRow.subtype == filters.subtype.value)
        if filters.country:
            q = q.where(EventRow.country == filters.country.value)
        if filters.region:
            q = q.where(EventRow.region.ilike(f"%{filters.region}%"))
        if filters.since:
            q = q.where(EventRow.timestamp >= filters.since)
        q = q.order_by(EventRow.timestamp.desc()).limit(filters.limit)

        now = datetime.now(timezone.utc)
        state_events = (
            [event for event in self._state_events() if event.is_relevant(now)]
            if filters.status == EventStatus.ACTIVE and not filters.include_inactive
            else []
        )

        # State events (aggregated zone markers) and raw source messages are
        # both kept visible. Previously `no_map=True` was set on a raw report
        # whenever its country/region/district matched a visible state marker.
        # That hid fresh source messages 1-20 seconds after they appeared,
        # because most sources deliver timestamps several minutes in the past
        # (e.g. "5 min ago" in bplaalert.ru, or the original message time in
        # radar-map.ru / telegram). The state marker is drawn at the oblast
        # centre while the raw report is drawn at its actual coordinates, so
        # the two do not overlap: MapView's pointEvents already offsets
        # markers that share coordinates.
        result: list[Event] = list(state_events)
        seen = {event.id for event in result}
        for row in self.db.scalars(q).all():
            event = _row_to_event(row)
            if not filters.include_inactive and not event.is_relevant(
                now, include_feed=filters.include_feed
            ):
                continue
            # In cloud mode the snapshot already carries state markers; prefer
            # live synthesized state rows when both exist, never draw twice.
            if event.id in seen:
                continue
            seen.add(event.id)
            result.append(event)
        result.sort(key=lambda item: item.timestamp, reverse=True)
        return result[:filters.limit]

    def all_recent(self, hours: int = 24) -> list[Event]:
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        return self.list(EventFilters(since=since, limit=5000))

    def list_inactive(self, limit: int = 100) -> list[Event]:
        rows = self.db.scalars(
            select(EventRow)
            .where(EventRow.status != EventStatus.ACTIVE.value)
            .order_by(EventRow.updated_at.desc())
            .limit(limit)
        ).all()
        return [_row_to_event(row) for row in rows]

    # -------------------------------------------------------------- lifecycle
    def prune_state(self, max_age_minutes: int = 10) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)
        stale = list(self.db.scalars(
            select(StateSourceRow.source).where(StateSourceRow.last_poll < cutoff)
        ).all())
        if not stale:
            return 0
        count = 0
        for source in stale:
            rows = self.db.scalars(select(StateRow).where(StateRow.source == source)).all()
            count += len(rows)
            for row in rows:
                self.db.delete(row)
            self.db.delete(self.db.get(StateSourceRow, source))
        self.db.commit()
        return count

    def expire_stale(self) -> list[Event]:
        now = datetime.now(timezone.utc)
        rows = self.db.scalars(
            select(EventRow).where(
                EventRow.status == EventStatus.ACTIVE.value,
                EventRow.expires_at.is_not(None),
                EventRow.expires_at <= now,
            )
        ).all()
        faded: list[Event] = []
        for row in rows:
            row.status = EventStatus.FADED.value
            row.opacity = 0.0
            row.updated_at = now
            faded.append(_row_to_event(row))
        if faded:
            self.db.commit()
        return faded

    def reconcile_stale_cancels(self, stale_minutes: int = 15) -> list[Event]:
        """Retroactively cancel active chains whose starter is stale.

        Fixes chains created before the `_cancellation_targets` dedup_key bug
        was fixed: those chains carry the cancel from other sources but never
        received it from the starter (e.g. radar-map.ru). Also catches chains
        whose cancel landed in a *different* event of the same region (the
        same dedup_key bug), so the check is done per (country, region,
        threat-family) and not per event_id.
        """
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(minutes=stale_minutes)

        active_rows = list(self.db.scalars(
            select(EventRow).where(EventRow.status == EventStatus.ACTIVE.value)
        ).all())
        if not active_rows:
            return []

        # Preload every cancel message in the last 24 h, grouped by the same
        # region+family key we use for state rows. A missile cancellation
        # closes a missile chain of that region even if the message landed in
        # a sibling chain because of the old dedup_key bug.
        recent_cancels = list(self.db.scalars(
            select(EventMessageRow)
            .where(EventMessageRow.phase == "cancel")
            .where(EventMessageRow.timestamp > now - timedelta(hours=24))
        ).all())

        def _region_key(r: str) -> str:
            s = (r or "").lower().strip()
            for suf in (" область", " край", " республика", " обл.", " г."):
                if s.endswith(suf):
                    s = s[: -len(suf)]
                    break
            return s

        def _family(event_type: str, subtype: str, chain: str) -> str:
            et = (event_type or "").lower()
            st = (subtype or "").lower()
            if chain == "rocket_danger" or et == "missile_threat" or st in (
                "cruise_missile", "ballistic", "kab"
            ):
                return "missile"
            return "uav"

        cancel_index: dict[tuple[str, str, str], datetime] = {}
        for msg in recent_cancels:
            country = msg.country or ""
            region_key = _region_key(msg.region or "")
            if not country:
                continue
            # Global cancels ("отбой по всем регионам") arrive with an empty
            # region field. Treat them as a wildcard for the whole country,
            # otherwise they never index and cancelled events stay active.
            if not region_key:
                region_key = "*"
            text = (msg.raw_text or "").lower()
            families: set[str] = set()
            if any(w in text for w in ("ракет", "авиац", "каб", "бомб", "missile")):
                families.add("missile")
            if any(w in text for w in ("бпла", "дрон", "uav", "уав", "пво", "тревог", "тривог")):
                families.add("uav")
            if not families and "отбой" in text:
                families = {"missile", "uav"}
            if not families:
                continue
            ts = _aware(msg.timestamp)
            for family in families:
                key = (country, region_key, family)
                if key not in cancel_index or cancel_index[key] < ts:
                    cancel_index[key] = ts
        if not cancel_index:
            return []

        updated: list[Event] = []
        for row in active_rows:
            meta = row.metadata_ or {}
            if meta.get("informational") or meta.get("feed_only") or meta.get("map_layer") == "lbs":
                # Feed-only publications and the front line are never "cancelled"
                # by stale threat reconciliation.
                continue
            if self._text_was_cancelled(
                row.raw_text or "", row.region or "", row.country, now
            ):
                row.status = EventStatus.CANCELLED.value
                row.opacity = 0.0
                row.updated_at = now
                updated.append(_row_to_event(row))
                continue
            family = _family(row.event_type, row.subtype or "", row.chain_type or "")
            key = (row.country, _region_key(row.region or ""), family)
            cancel_ts = cancel_index.get(key) or cancel_index.get(
                (row.country, "*", family)
            )
            if cancel_ts is None:
                continue

            messages = self.db.scalars(
                select(EventMessageRow).where(EventMessageRow.event_id == row.id)
            ).all()
            if not messages:
                continue
            latest_by_source: dict[str, EventMessageRow] = {}
            for m in messages:
                prev = latest_by_source.get(m.source)
                if prev is None or _aware(m.timestamp) > _aware(prev.timestamp):
                    latest_by_source[m.source] = m
            active_starters = [s for s, m in latest_by_source.items() if m.phase != "cancel"]
            if not active_starters:
                continue

            all_stale = True
            for source in active_starters:
                source_last = _aware(latest_by_source[source].timestamp)
                if (now - source_last).total_seconds() < stale_minutes * 60:
                    all_stale = False
                    break
                if source_last >= cancel_ts:
                    all_stale = False
                    break
            if all_stale:
                row.status = EventStatus.CANCELLED.value
                row.opacity = 0.0
                row.updated_at = now
                updated.append(_row_to_event(row))
        if updated:
            self.db.commit()
        return updated

    def cancel_matching(self, country: str, region: str, **kwargs) -> list[Event]:
        """Legacy helper: message-ledger ingest handles cancellations itself."""
        return []

    def delete_older_than(self, hours: int = 48) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        result = self.db.execute(delete(EventRow).where(EventRow.timestamp < cutoff))
        self.db.commit()
        return result.rowcount or 0

    def purge_source(self, source: str) -> dict[str, int]:
        """Remove a source and every event/message/state row it produced."""
        prefix = f"{source}:"
        event_ids = list(
            self.db.scalars(
                select(EventRow.id).where(
                    or_(
                        EventRow.source == source,
                        EventRow.source.startswith(prefix),
                    )
                )
            ).all()
        )
        messages = self.db.execute(
            delete(EventMessageRow).where(
                or_(
                    EventMessageRow.source == source,
                    EventMessageRow.source.startswith(prefix),
                    EventMessageRow.event_id.in_(event_ids),
                )
            )
        ).rowcount or 0
        events = (
            self.db.execute(delete(EventRow).where(EventRow.id.in_(event_ids))).rowcount or 0
            if event_ids else 0
        )
        state_rows = self.db.execute(
            delete(StateRow).where(StateRow.source == source)
        ).rowcount or 0
        state_sources = self.db.execute(
            delete(StateSourceRow).where(StateSourceRow.source == source)
        ).rowcount or 0
        self.db.commit()
        return {
            "events": events,
            "messages": messages,
            "state_rows": state_rows,
            "state_sources": state_sources,
        }

    def prune_older_than(self, hours: float = 24) -> dict[str, int]:
        """Delete all stored material older than `hours`, including history."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        old_ids = list(
            self.db.scalars(
                select(EventRow.id).where(
                    or_(
                        EventRow.timestamp < cutoff,
                        EventRow.updated_at < cutoff,
                    ),
                    EventRow.source != "svo-lbs",
                )
            ).all()
        )
        messages = self.db.execute(
            delete(EventMessageRow).where(
                or_(
                    EventMessageRow.timestamp < cutoff,
                    EventMessageRow.event_id.in_(old_ids),
                )
            )
        ).rowcount or 0
        events = (
            self.db.execute(delete(EventRow).where(EventRow.id.in_(old_ids))).rowcount or 0
            if old_ids else 0
        )
        state_rows = self.db.execute(
            delete(StateRow).where(StateRow.stamp < cutoff)
        ).rowcount or 0
        state_sources = self.db.execute(
            delete(StateSourceRow).where(StateSourceRow.last_poll < cutoff)
        ).rowcount or 0
        self.db.commit()
        return {
            "events": events,
            "messages": messages,
            "state_rows": state_rows,
            "state_sources": state_sources,
        }

    def prune_inactive(self, max_age_minutes: int = 60) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)
        old_ids = list(
            self.db.scalars(
                select(EventRow.id).where(
                    EventRow.status != EventStatus.ACTIVE.value,
                    EventRow.updated_at < cutoff,
                )
            )
        )
        if old_ids:
            self.db.execute(delete(EventMessageRow).where(EventMessageRow.event_id.in_(old_ids)))
        result = self.db.execute(
            delete(EventRow).where(
                EventRow.status != EventStatus.ACTIVE.value,
                EventRow.updated_at < cutoff,
            )
        )
        self.db.commit()
        return result.rowcount or 0

    def stats(self) -> Stats:
        rows = self.all_recent(24)
        now = datetime.now(timezone.utc)
        by_type: dict[str, int] = {}
        by_country: dict[str, int] = {}
        last_hour = 0
        for event in rows:
            by_type[event.event_type.value] = by_type.get(event.event_type.value, 0) + 1
            by_country[event.country.value] = by_country.get(event.country.value, 0) + 1
            if event.timestamp >= now - timedelta(hours=1):
                last_hour += 1
        total = self.db.scalar(select(func.count()).select_from(EventRow)) or 0
        return Stats(
            total=total,
            last_hour=last_hour,
            last_24h=len(rows),
            by_type=by_type,
            by_country=by_country,
        )
