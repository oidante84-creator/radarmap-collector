"""Database engine/session setup. SQLite by default, PostGIS via DATABASE_URL."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterator
from pathlib import Path

from sqlalchemy import create_engine, inspect, select, text, update
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


def _build_engine():
    url = settings.database_url
    if url.startswith("sqlite:"):
        # Ensure the parent directory exists (e.g. ./data/events.db).
        path_part = url.split("///", 1)[-1]
        if path_part and path_part != ":memory:":
            Path(path_part).parent.mkdir(parents=True, exist_ok=True)
        return create_engine(url, connect_args={"check_same_thread": False})
    return create_engine(url, pool_pre_ping=True)


engine = _build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    from . import models  # noqa: F401  (register tables)

    Base.metadata.create_all(bind=engine)
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    migrations = {
        "events": {
            "status": "ALTER TABLE events ADD COLUMN status VARCHAR(16) DEFAULT 'active'",
            "expires_at": "ALTER TABLE events ADD COLUMN expires_at DATETIME",
            "chain_type": "ALTER TABLE events ADD COLUMN chain_type VARCHAR(64) DEFAULT ''",
            "opacity": "ALTER TABLE events ADD COLUMN opacity FLOAT DEFAULT 1.0",
            "scope": "ALTER TABLE events ADD COLUMN scope VARCHAR(16) DEFAULT ''",
        },
        "event_messages": {
            "message_key": "ALTER TABLE event_messages ADD COLUMN message_key VARCHAR(64)",
        },
        "state_sources": {
            "cleared": "ALTER TABLE state_sources ADD COLUMN cleared JSON DEFAULT '[]'",
        },
        "nlp_templates": {
            "vector": "ALTER TABLE nlp_templates ADD COLUMN vector JSON DEFAULT '[]'",
            "hits": "ALTER TABLE nlp_templates ADD COLUMN hits INTEGER DEFAULT 1",
        },
        "state_rows": {
            "fade_ttl": "ALTER TABLE state_rows ADD COLUMN fade_ttl FLOAT DEFAULT 0",
            "fade_tau": "ALTER TABLE state_rows ADD COLUMN fade_tau FLOAT DEFAULT 0",
            "base_opacity": "ALTER TABLE state_rows ADD COLUMN base_opacity FLOAT DEFAULT 1.0",
        },
    }
    with engine.begin() as connection:
        for table, additions in migrations.items():
            if table not in tables:
                continue
            existing = {column["name"] for column in inspector.get_columns(table)}
            for name, statement in additions.items():
                if name not in existing:
                    connection.exec_driver_sql(statement)

    _repair_json_columns()
    _cleanup_old_lbs()
    _revive_lbs()
    _enforce_message_identity()
    _reclassify_informational()
    _reclassify_mvsh()
    _unmark_false_informational()
    _restore_source_coords()
    _fix_neptun_regions()
    _fix_neptun_direction_reports()
    _regeo_local_events()
    _fix_place_ref_coords()
    _fix_false_region_events()
    _fix_locality_region_events()
    _fix_stale_localities()
    _fix_direction_targets()
    _fix_directions_from_text()
    _clear_false_air_defense()
    _add_multi_region_metadata()
    _normalize_expiry_format()
    _fix_original_timestamps()
    _fix_fade_expiry()
    _remove_firms_events()

    # The removed source must not survive in persisted history, and no stored
    # material older than a day is kept after (re)start.
    from .repository import EventRepository

    with SessionLocal() as db:
        repository = EventRepository(db)
        removed = repository.purge_source("app.maxln.ru")
        pruned = repository.prune_older_than(24)
        if any(removed.values()) or any(pruned.values()):
            logger.info("startup cleanup: removed source=%s, older-than-24h=%s", removed, pruned)


_INVALID_JSON_ESCAPE = re.compile(r'(?<!\\)\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})')


def _repair_json_text(raw: str) -> str | None:
    r"""Escape literal `\u` sequences that are not valid JSON unicode escapes.

    Source messages sometimes contain text like `\u043!`; if it reaches the
    database unescaped, SQLAlchemy cannot deserialize the JSON column at all.
    Returns None when nothing could be repaired.
    """
    try:
        json.loads(raw)
        return None
    except (ValueError, TypeError):
        pass
    fixed = _INVALID_JSON_ESCAPE.sub(r"\\\\", raw)
    try:
        json.loads(fixed)
    except (ValueError, TypeError):
        return None
    return fixed


def _repair_json_columns() -> None:
    """Make sure corrupted stored JSON never prevents the app from starting."""
    for table, column, key in (
        ("events", "metadata", "id"),
        ("events", "geometry", "id"),
        ("state_sources", "cleared", "source"),
    ):
        with engine.begin() as connection:
            for row_id, raw in connection.execute(
                text(f"SELECT {key}, {column} FROM {table} WHERE {column} IS NOT NULL")
            ).fetchall():
                if not isinstance(raw, str):
                    continue
                fixed = _repair_json_text(raw)
                if fixed is None:
                    continue
                connection.execute(
                    text(f"UPDATE {table} SET {column} = :value WHERE {key} = :key"),
                    {"value": fixed, "key": row_id},
                )
                logger.warning("repaired invalid JSON in %s.%s (%s)", table, column, row_id)


def _reclassify_informational() -> None:
    """Mark already stored summaries / "no fixations" reports as feed-only."""
    from .models import EventRow
    from .nlp.extractor import informational_flags
    from .nlp.past_reports import is_past_report

    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            info_only, info_clear = informational_flags(row.raw_text or "")
            if not info_only and is_past_report(row.raw_text or ""):
                # Overnight summaries ("за прошедшую ночь уничтожено 852
                # БПЛА", "сегодня ночью сбит БПЛА") are informational, not
                # active threats. Existing rows created before this check
                # existed must be reclassified at startup.
                info_only = True
                info_clear = False
            if not info_only:
                continue
            metadata = dict(row.metadata_ or {})
            if (
                metadata.get("informational")
                and metadata.get("no_map")
                and bool(metadata.get("clear_region")) == info_clear
            ):
                continue
            metadata["informational"] = True
            metadata["no_map"] = True
            if info_clear:
                metadata["clear_region"] = True
            else:
                metadata.pop("clear_region", None)
            row.metadata_ = metadata
            row.event_type = "other"
            row.subtype = "unknown"
            changed += 1
        if changed:
            db.commit()
            logger.info("reclassified %d informational events", changed)


def _reclassify_mvsh() -> None:
    """Fix stored МВШ/МРШ reports drawn as FPV/UAV or in a wrong region."""
    from .models import EventRow
    from .nlp.gazetteer import RU_REGION_CENTRES, normalize_text

    crimea = {"республика крым", "автономная республика крым", "крым", "севастополь"}
    centre = RU_REGION_CENTRES.get("Республика Крым", (44.95, 34.1))
    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            lowered = normalize_text(row.raw_text or "")
            if not re.search(r"\b(мвш|мрш)\b", lowered):
                continue
            meta = dict(row.metadata_ or {})
            if meta.get("informational") or meta.get("no_map"):
                continue
            if row.event_type != "other" or row.subtype != "balloon":
                row.event_type = "other"
                row.subtype = "balloon"
                changed += 1
            if (
                normalize_text(row.region or "") not in crimea
                and any(word in lowered for word in
                        ("керченск", "керчь", "курортное", "глазовк", "мыс зюк"))
            ):
                row.region = "Республика Крым"
                row.lat, row.lon = centre[0], centre[1]
                changed += 1
        if changed:
            db.commit()
            logger.info("reclassified %d МВШ/МРШ map designations", changed)


def _unmark_false_informational() -> None:
    """Undo model-only informational flags on explicit threat reports."""
    from .models import EventRow
    from .nlp.gazetteer import normalize_text

    phrases = (
        "ракетная опасность", "ракетной опасности", "ракетная угроза",
        "воздушная тревога", "повітряна тривога", "авиационная опасность",
        "опасность по бпла", "небезпека по бпла", "тревога по бпла",
        "фиксация бпла", "бпла курсом", "управляемая авиабомба",
    )
    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            meta = dict(row.metadata_ or {})
            if not meta.get("informational"):
                continue
            lowered = normalize_text(row.raw_text or "")
            if not any(phrase in lowered for phrase in phrases):
                continue
            meta.pop("informational", None)
            meta.pop("no_map", None)
            meta.pop("clear_region", None)
            row.metadata_ = meta
            if row.event_type == "other":
                row.event_type = (
                    "missile_threat" if "ракет" in lowered or "авиац" in lowered
                    else "uav_sighting" if "бпла" in lowered or "дрон" in lowered
                    else "other"
                )
                if row.subtype == "unknown":
                    row.subtype = (
                        "cruise_missile" if row.event_type == "missile_threat"
                        else "reconnaissance" if row.event_type == "uav_sighting"
                        else "unknown"
                    )
            changed += 1
        if changed:
            db.commit()
            logger.info("restored %d false-informational alerts", changed)


def _cleanup_old_lbs() -> None:
    """Drop front-line rows stored before segments got unique dedup keys."""
    with engine.begin() as connection:
        ids = connection.execute(
            text("SELECT id FROM events WHERE source = 'svo-lbs' "
                 "AND dedup_key NOT LIKE 'lbs|%'")
        ).scalars().all()
        for event_id in ids:
            connection.execute(
                text("DELETE FROM event_messages WHERE event_id = :id"), {"id": event_id}
            )
            connection.execute(text("DELETE FROM events WHERE id = :id"), {"id": event_id})
        if ids:
            logger.info("removed %d obsolete front-line rows", len(ids))


def _revive_lbs() -> None:
    """Front-line segments faded by the old 90-minute TTL must return."""
    with engine.begin() as connection:
        rows = connection.execute(
            text("SELECT id, metadata FROM events WHERE source = 'svo-lbs' "
                 "AND (status != 'active' OR expires_at IS NOT NULL)")
        ).fetchall()
        for row_id, raw_meta in rows:
            try:
                meta = json.loads(raw_meta or "{}")
            except (ValueError, TypeError):
                meta = {}
            meta.pop("fade", None)
            meta.pop("fade_ttl", None)
            connection.execute(
                text("UPDATE events SET status = 'active', opacity = 1.0, "
                     "expires_at = NULL, metadata = :meta WHERE id = :id"),
                {"meta": json.dumps(meta, ensure_ascii=False), "id": row_id},
            )
        if rows:
            logger.info("revived %d front-line segments", len(rows))


def _restore_source_coords() -> None:
    """Restore coordinates published by coordinate-based sources.

    Earlier re-geocoding migrations moved neptun pins to the centre of a
    locality named in the text (~10 km off). The source's own position is
    authoritative and is kept in metadata.positions / source_lat. Raw SQL is
    used deliberately: a bulk ORM flush can hit StaleDataError on rows that
    other startup migrations touched in the same identity map.
    """
    changed = 0
    with engine.begin() as connection:
        rows = connection.execute(
            text("SELECT id, lat, lon, source, metadata FROM events")
        ).fetchall()
        for row_id, lat_now, lon_now, source, raw_meta in rows:
            try:
                meta = json.loads(raw_meta or "{}")
            except (ValueError, TypeError):
                continue
            if not isinstance(meta, dict):
                continue
            if not meta.get("geo_source") and "neptun" not in (source or "").lower():
                continue
            positions = meta.get("positions")
            first = positions[0] if isinstance(positions, list) and positions else {}
            lat = meta.get("source_lat", first.get("lat") if isinstance(first, dict) else None)
            lon = meta.get("source_lng", first.get("lng") if isinstance(first, dict) else None)
            if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
                continue
            if lat_now is not None and lon_now is not None and (
                abs(float(lat_now) - float(lat)) <= 0.001
                and abs(float(lon_now) - float(lon)) <= 0.001
            ) and meta.get("geo_source"):
                continue
            meta["geo_source"] = True
            connection.execute(
                text("UPDATE events SET lat = :lat, lon = :lon, metadata = :meta WHERE id = :id"),
                {"lat": float(lat), "lon": float(lon),
                 "meta": json.dumps(meta, ensure_ascii=False), "id": row_id},
            )
            changed += 1
    if changed:
        logger.info("restored %d source coordinates", changed)


def _fix_neptun_regions() -> None:
    """Use the oblast explicitly written in a neptun message for its region.

    Older builds used the village `place` as the region, so reports such as
    "Жовті Води, Дніпропетровська область" landed in Кировоградская область.
    """
    from .nlp.gazetteer import find_region

    changed = 0
    with engine.begin() as connection:
        rows = connection.execute(
            text("SELECT id, region, raw_text FROM events WHERE source LIKE '%neptun%'")
        ).fetchall()
        for row_id, region, raw in rows:
            located = find_region(raw or "")
            if not located or located[0] == region:
                continue
            connection.execute(
                text("UPDATE events SET region = :region, country = 'UA' WHERE id = :id"),
                {"region": located[0], "id": row_id},
            )
            changed += 1
    if changed:
        logger.info("fixed %d neptun regions from source text", changed)


def _fix_neptun_direction_reports() -> None:
    """Direction reports must sit on the Ukrainian target, not a RU namesake.

    «Павлоград» exists in Омская область too and «Холми» resolves to a RU
    raion, but the source explicitly labels these reports as Ukrainian. Use
    the source oblast as the tie-breaker and the shared resolver.
    """
    import re
    from collections import Counter

    from .nlp.gazetteer import canonical_region, resolve_direction_target

    oblast_re = re.compile(r",\s*([А-Яа-яІіЇїЄєA-Za-z\- ]+?\s+область)", re.IGNORECASE)
    target_re = re.compile(r"курсом на\s+([^.,;]+)", re.IGNORECASE)
    with engine.begin() as connection:
        rows = connection.execute(
            text("SELECT id, region, confidence, raw_text, metadata, lat, lon "
                 "FROM events WHERE source LIKE '%neptun%'")
        ).fetchall()
        known: dict[str, str] = {}
        for _id, region, _conf, raw, _meta, _lat, _lon in rows:
            match = oblast_re.search(raw or "")
            if match:
                canonical = canonical_region(match.group(1))
                if canonical:
                    for token in re.findall(r"[А-Яа-яІіЇїЄєA-Za-z\-]{4,}", (raw or "")):
                        known.setdefault(token.lower(), canonical)
        changed = 0
        for row_id, region, confidence, raw, meta_json, lat, lon in rows:
            lowered = (raw or "").lower()
            if not re.search(r"курсом на|в направлении", lowered):
                continue
            target = target_re.search(raw or "")
            try:
                meta = json.loads(meta_json or "{}")
            except (ValueError, TypeError):
                meta = {}
            source_region = meta.get("source_oblast") or ""
            expected = canonical_region(source_region) if source_region else ""
            if not expected and target:
                votes = Counter(
                    canonical for token, canonical in known.items()
                    if token in target.group(1).lower()
                )
                if votes:
                    expected = votes.most_common(1)[0][0]
            from .nlp.gazetteer import resolve_direction_targets
            points = resolve_direction_targets(raw or "", expected)
            if not points:
                continue
            place_lat, place_lon = float(points[0]["lat"]), float(points[0]["lon"])
            region = points[0]["region"] or region
            meta["direction_report"] = True
            meta["direction_target"] = points[0]["name"]
            meta["direction_approximate"] = bool(points[0].get("approximate"))
            meta["direction_targets"] = points
            meta["target_lat"] = place_lat
            meta["target_lon"] = place_lon
            if len(points) > 1:
                meta["locations"] = [{
                    "type": "locality", "name": item.get("name") or "",
                    "district": "", "region": item.get("region") or region,
                    "lat": float(item["lat"]), "lon": float(item["lon"]),
                } for item in points]
            meta.setdefault("source_lat", lat)
            meta.setdefault("source_lng", lon)
            new_confidence = min(float(confidence or 0.5), 0.55)
            connection.execute(
                text("UPDATE events SET region = :region, confidence = :confidence, "
                     "subtype = 'reconnaissance', lat = :lat, lon = :lon, "
                     "metadata = :meta WHERE id = :id"),
                {"region": region, "confidence": new_confidence,
                 "lat": place_lat, "lon": place_lon,
                 "meta": json.dumps(meta, ensure_ascii=False), "id": row_id},
            )
            changed += 1
        if changed:
            logger.info("fixed %d neptun direction reports", changed)


def _fix_place_ref_coords() -> None:
    """Reposition events whose `place_ref` oblast contradicts stored coords."""
    from .models import EventRow
    from .nlp.gazetteer import (
        RU_REGION_CENTRES,
        canonical_region,
        locality_for_raion_ref,
        region_from_slug,
        reverse_geocode,
    )

    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            metadata = dict(row.metadata_ or {})
            place_ref = str(metadata.get("place_ref") or "")
            if not place_ref.startswith("raion:") or row.lat is None or row.lon is None:
                continue
            region = canonical_region(row.region or "")
            slug = place_ref.split("/", 1)[0].replace("raion:", "")
            ref_region = canonical_region(region_from_slug(slug))
            if not ref_region:
                continue
            # The stored region label may already be correct while the
            # coordinates still point into another oblast — check the
            # coordinates themselves, not just the label.
            zone = reverse_geocode(row.lat, row.lon)
            if zone and canonical_region(zone["region"]) == ref_region:
                continue
            locality = locality_for_raion_ref(place_ref, ref_region)
            if not locality:
                # Never stack an unresolved raion on the oblast centre or wipe
                # its district shading; keep the report until it can be placed.
                continue
            row.lat, row.lon = locality.lat, locality.lon
            metadata["locality"] = locality.name
            metadata.pop("district", None)
            metadata["locations"] = [{
                "type": "district", "name": locality.name,
                "district": locality.name, "region": ref_region,
                "lat": locality.lat, "lon": locality.lon,
            }]
            row.region = ref_region
            row.metadata_ = metadata
            changed += 1
        if changed:
            db.commit()
            logger.info("re-geocoded %d place_ref events", changed)


def _fix_false_region_events() -> None:
    """Reposition events mis-geocoded by a fuzzy region-name match.

    "Краснояружском" used to match the short stems of both Краснодарский and
    Красноярский край, so a Белгород rocket alert was drawn in Красноярск.
    Trust the region in the sender label when it contradicts the coordinates.
    """
    from .models import EventMessageRow, EventRow
    from .nlp.gazetteer import (
        RU_REGION_CENTRES,
        canonical_region,
        find_region_in_label,
        reverse_geocode,
    )

    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            if row.lat is None or row.lon is None:
                continue
            lowered = (row.raw_text or "").lower()
            hint = ""
            for token, explicit in (
                ("днр", "Донецкая Народная Республика"),
                ("лнр", "Луганская Народная Республика"),
            ):
                if re.search(rf"(?<![а-я]){token}(?![а-я])", lowered):
                    hint = explicit
                    break
            if not hint:
                hint = find_region_in_label(row.source or "")
            if not hint or hint not in RU_REGION_CENTRES:
                continue
            if canonical_region(row.region or "") == hint:
                continue
            zone = reverse_geocode(row.lat, row.lon)
            if zone and canonical_region(zone["region"]) == hint:
                continue
            centre = RU_REGION_CENTRES[hint]
            row.region = hint
            row.lat, row.lon = centre
            metadata = dict(row.metadata_ or {})
            metadata.pop("district", None)
            metadata["locations"] = []
            row.metadata_ = metadata
            for message in db.scalars(
                select(EventMessageRow).where(EventMessageRow.event_id == row.id)
            ).all():
                message.region = hint
                message.lat, message.lon = centre
            changed += 1
        if changed:
            db.commit()
            logger.info("re-geocoded %d false-region events", changed)


def _add_multi_region_metadata() -> None:
    """Populate region lists for already stored multi-territory messages."""
    from .models import EventRow
    from .nlp.gazetteer import find_regions_in_text

    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            metadata = dict(row.metadata_ or {})
            if metadata.get("informational"):
                continue
            territories = find_regions_in_text(
                row.raw_text or "", row.country, row.region or ""
            )
            stored = metadata.get("regions")
            if stored == territories:
                continue
            if len(territories) < 2:
                if not stored:
                    continue
                metadata.pop("regions", None)
            else:
                metadata["regions"] = territories
            row.metadata_ = metadata
            changed += 1
        if changed:
            db.commit()
            logger.info("added region lists to %d multi-territory events", changed)


def _clear_false_air_defense() -> None:
    """Remove shootdown badges from threat icons created by older parsers."""
    from .models import EventRow

    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            metadata = dict(row.metadata_ or {})
            if not metadata.get("air_defense") or metadata.get("defense_work"):
                continue
            if row.event_type == "air_defense":
                continue
            metadata.pop("air_defense", None)
            metadata.pop("defense_target", None)
            row.metadata_ = metadata
            changed += 1
        if changed:
            db.commit()
            logger.info("cleared %d false air-defence badges", changed)


def _fix_locality_region_events() -> None:
    """Prefer a locality named in the text over a district stem in another oblast.

    Example: "Луганск Алчевск ... Фиксации бпла Михайловка" was geocoded to
    Михайловский район Рязанской области instead of the Luhansk region.
    """
    from .models import EventMessageRow, EventRow
    from .normalization import source_has_coords
    from .nlp.gazetteer import canonical_region, find_named_localities

    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            metadata = dict(row.metadata_ or {})
            if metadata.get("no_map") or metadata.get("informational"):
                continue
            if metadata.get("geo_source") or source_has_coords(row.source or ""):
                continue
            locations = metadata.get("locations") or []
            if not isinstance(locations, list) or not locations:
                continue
            named = find_named_localities(row.raw_text or "")
            if not named:
                continue
            locality = named[0][0]
            local_region = canonical_region(locality.region)
            if not local_region:
                continue
            current = canonical_region(row.region or "")
            first = locations[0] if isinstance(locations[0], dict) else {}
            existing_names = {
                str(item.get("name") or "") for item in locations if isinstance(item, dict)
            }
            expected_names = {item[0].name for item in named}
            already_localities = (
                first.get("type") == "locality"
                and current == local_region
                and expected_names <= existing_names
            )
            if already_localities:
                continue
            row.region = local_region
            row.lat, row.lon = locality.lat, locality.lon
            metadata["locality"] = locality.name
            metadata.pop("district", None)
            metadata["locations"] = [
                {
                    "type": "locality", "name": item[0].name,
                    "district": item[0].district, "region": local_region,
                    "lat": item[0].lat, "lon": item[0].lon,
                }
                for item in named
            ]
            row.metadata_ = metadata
            for message in db.scalars(
                select(EventMessageRow).where(EventMessageRow.event_id == row.id)
            ).all():
                message.region = local_region
                message.lat, message.lon = locality.lat, locality.lon
            changed += 1
        if changed:
            db.commit()
            logger.info("re-geocoded %d named-locality events", changed)


def _fix_stale_localities() -> None:
    """Repair saved coordinates of localities named in the message text.

    The global city index can resolve "Михайловка" to another oblast. Older
    builds stored those wrong coordinates in the event row and in
    metadata.locations; re-geocode every named locality inside the event region.
    """
    from .models import EventRow
    from .normalization import source_has_coords
    from .nlp.gazetteer import (
        canonical_region, find_named_localities, find_place, geocode_point,
        reverse_geocode,
    )
    from types import SimpleNamespace

    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            metadata = json.loads(json.dumps(row.metadata_ or {}, ensure_ascii=False))
            if metadata.get("geo_source") or source_has_coords(row.source or ""):
                continue
            named = find_named_localities(row.raw_text or "", row.region or "")
            if not named:
                place = find_place(row.raw_text or "")
                if not place:
                    continue
                named = [(SimpleNamespace(
                    name=place.region, district="", lat=place.lat, lon=place.lon,
                ), 0)]
            localities = [item[0] for item in named]
            region = canonical_region(row.region or "")
            original = json.dumps(metadata, ensure_ascii=False, sort_keys=True)

            # Main marker: keep it on a locality inside the declared region.
            if row.lat is not None and row.lon is not None:
                zone = reverse_geocode(row.lat, row.lon)
                if zone and canonical_region(zone["region"]) != region:
                    row.lat, row.lon = localities[0].lat, localities[0].lon
                    # Drop district-level matches from the wrong oblast:
                    # rebuild the list from localities named in the text.
                    metadata["locations"] = [
                        {
                            "type": "locality", "name": item.name,
                            "district": item.district, "region": region,
                            "lat": item.lat, "lon": item.lon,
                        }
                        for item in localities
                    ]
                    metadata.pop("district", None)

            updated = []
            for entry in metadata.get("locations") or []:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "")
                point = geocode_point(name, entry.get("region") or row.region or "", row.country)
                if point:
                    entry["lat"], entry["lon"] = point
                    entry["region"] = region
                updated.append(entry)
            if updated:
                metadata["locations"] = updated
            if json.dumps(metadata, ensure_ascii=False, sort_keys=True) != original:
                row.metadata_ = metadata
                changed += 1
        if changed:
            db.commit()
            logger.info("re-geocoded %d stale locality events", changed)


def _fix_direction_targets() -> None:
    """Re-geocode saved arrow targets inside the event's own region."""
    from .models import EventRow
    from .nlp.gazetteer import geocode_point

    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            # Deep copy: mutating the loaded JSON in place would make
            # SQLAlchemy see no change and skip the UPDATE.
            metadata = json.loads(json.dumps(row.metadata_ or {}, ensure_ascii=False))
            targets = metadata.get("direction_targets")
            if not isinstance(targets, list) or not targets:
                continue
            before = json.dumps({
                "targets": targets,
                "target_lat": metadata.get("target_lat"),
                "target_lon": metadata.get("target_lon"),
            }, ensure_ascii=False, sort_keys=True)
            updated = []
            for target in targets:
                if not isinstance(target, dict):
                    continue
                name = str(target.get("name") or "")
                point = geocode_point(name, row.region or "", row.country)
                if point:
                    target["lat"], target["lon"] = point
                updated.append(target)
            after = {
                "targets": updated,
                "target_lat": updated[0]["lat"] if updated else metadata.get("target_lat"),
                "target_lon": updated[0]["lon"] if updated else metadata.get("target_lon"),
            }
            if json.dumps(after, ensure_ascii=False, sort_keys=True) != before:
                metadata["direction_targets"] = updated
                # Frontend falls back to these when the targets list is absent.
                if updated:
                    metadata["target"] = updated[0]["name"]
                    metadata["target_lat"] = updated[0]["lat"]
                    metadata["target_lon"] = updated[0]["lon"]
                row.metadata_ = metadata
                changed += 1
        if changed:
            db.commit()
            logger.info("re-geocoded %d direction targets", changed)


def _fix_original_timestamps() -> None:
    """Show the first source publication time for already stored chains."""
    from .models import EventMessageRow, EventRow
    from .normalization import to_utc

    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            stamps = [
                to_utc(m.timestamp) for m in db.scalars(
                    select(EventMessageRow).where(
                        EventMessageRow.event_id == row.id,
                        EventMessageRow.phase != "cancel",
                    )
                ).all()
            ]
            if not stamps:
                continue
            first = min(stamps)
            if abs((to_utc(row.timestamp) - first).total_seconds()) > 2:
                row.timestamp = first
                changed += 1
        if changed:
            db.commit()
            logger.info("restored %d original timestamps", changed)


def _fix_directions_from_text() -> None:
    """Fill missing direction targets for saved multi-territory messages."""
    from .models import EventRow
    from .nlp.extractor import extract_event
    from .schemas import Country
    from .normalization import to_utc

    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            metadata = json.loads(json.dumps(row.metadata_ or {}, ensure_ascii=False))
            if metadata.get("direction_targets"):
                continue
            try:
                parsed = extract_event(
                    row.raw_text or "", source=row.source or "",
                    default_country=Country(row.country or "OTHER"),
                    timestamp=to_utc(row.timestamp), region_hint=row.region or "",
                )
            except Exception:
                continue
            if parsed is None:
                continue
            pm = parsed.metadata or {}
            targets = pm.get("direction_targets")
            if targets:
                metadata["direction_targets"] = targets
                metadata["target"] = pm.get("target")
                metadata["target_lat"] = pm.get("target_lat")
                metadata["target_lon"] = pm.get("target_lon")
            if pm.get("aviation_focus"):
                metadata["aviation_focus"] = True
            if json.dumps(metadata, ensure_ascii=False, sort_keys=True) != json.dumps(
                row.metadata_ or {}, ensure_ascii=False, sort_keys=True
            ):
                row.metadata_ = metadata
                changed += 1
        if changed:
            db.commit()
            logger.info("restored %d direction targets from text", changed)


def _normalize_expiry_format() -> None:
    """Convert legacy ISO strings to the DATETIME format SQLAlchemy binds.

    Old migrations wrote `expires_at` with `datetime.isoformat()` ("T" and a
    UTC offset). SQLite stores DATETIME as plain text, so comparisons against
    normal SQLAlchemy-bound values silently failed and stale events stayed
    active forever.
    """
    with engine.begin() as connection:
        connection.execute(text(
            "UPDATE events SET expires_at = REPLACE(REPLACE(expires_at, 'T', ' '), '+00:00', '') "
            "WHERE expires_at LIKE '%T%'"
        ))


def _fix_fade_expiry() -> None:
    """Recompute expiry of stored events from their last real confirmation."""
    from datetime import datetime, timedelta, timezone

    from .lifetime import ttl_minutes

    with engine.begin() as connection:
        rows = connection.execute(text(
            "SELECT e.id, e.event_type, COALESCE(e.subtype, ''), COALESCE(e.confidence, 1), "
            "COALESCE(e.source, ''), COALESCE(e.raw_text, ''), COALESCE(e.metadata, '{}'), "
            "(SELECT MAX(m.timestamp) FROM event_messages m "
            "WHERE m.event_id = e.id AND m.phase != 'cancel') "
            "FROM events e WHERE e.status = 'active'"
        )).fetchall()
        now = datetime.now(timezone.utc)
        expired_count = 0
        for event_id, event_type, subtype, confidence, source, raw_text, raw_metadata, last_seen in rows:
            if not last_seen:
                continue
            try:
                metadata = json.loads(raw_metadata or "{}")
            except ValueError:
                continue
            if (
                metadata.get("informational")
                or metadata.get("no_map")
                or metadata.get("map_state")
                or metadata.get("cancellation")
                or metadata.get("map_layer") == "lbs"
            ):
                continue
            ttl = ttl_minutes(
                event_type, subtype, str(metadata.get("chain_type") or ""),
                confidence, source, metadata, metadata.get("fade_ttl"), raw_text,
            )
            if isinstance(last_seen, str):
                try:
                    last_seen = datetime.fromisoformat(last_seen.replace("Z", "+00:00"))
                except ValueError:
                    continue
            if last_seen.tzinfo is None:
                last_seen = last_seen.replace(tzinfo=timezone.utc)
            expires = last_seen + timedelta(minutes=ttl)
            expired = expires <= now
            metadata["fade_ttl"] = ttl
            connection.execute(text(
                "UPDATE events SET expires_at = :expires, status = :status, opacity = :opacity, "
                "metadata = :metadata WHERE id = :id"
            ), {
                # Bind a real datetime: SQLite compares DATETIME columns as
                # text, and an ISO string with "T" and an offset sorts after
                # SQLAlchemy's "YYYY-MM-DD HH:MM:SS" values, so expire_stale()
                # would never see these rows as due.
                "expires": expires,
                "status": "faded" if expired else "active",
                "opacity": 0.0 if expired else 1.0,
                "metadata": json.dumps(metadata, ensure_ascii=False),
                "id": event_id,
            })
            expired_count += int(expired)
        if expired_count:
            logger.info("expired %d stale events on startup", expired_count)


def _remove_firms_events() -> None:
    """NASA FIRMS fire hotspots are not part of this project's feed."""
    with engine.begin() as connection:
        ids = connection.execute(
            text("SELECT id FROM events WHERE source = 'nasa_firms'")
        ).scalars().all()
        for event_id in ids:
            connection.execute(
                text("DELETE FROM event_messages WHERE event_id = :id"), {"id": event_id}
            )
            connection.execute(text("DELETE FROM events WHERE id = :id"), {"id": event_id})
        removed_state = connection.execute(
            text("DELETE FROM state_rows WHERE source = 'nasa_firms'")
        ).rowcount or 0
        connection.execute(text("DELETE FROM state_sources WHERE source = 'nasa_firms'"))
        if ids or removed_state:
            logger.info("removed %d satellite fire events", len(ids))


def _regeo_local_events() -> None:
    """Move already stored district/city events off the oblast centre."""
    from .models import EventMessageRow, EventRow
    from .normalization import source_has_coords
    from .nlp.gazetteer import (
        RU_REGION_CENTRES,
        canonical_region,
        country_for_region,
        district_by_name,
        find_city_in_text,
        find_district,
        find_locations,
        find_named_localities,
        normalize_text,
        reverse_geocode,
    )

    with SessionLocal() as db:
        changed = 0
        for row in db.scalars(select(EventRow)).all():
            metadata = dict(row.metadata_ or {})
            if metadata.get("no_map") or metadata.get("informational"):
                continue
            region = row.region or ""
            raw = row.raw_text or ""
            if metadata.get("geo_source") or source_has_coords(row.source or ""):
                zone = reverse_geocode(row.lat, row.lon) if row.lat is not None and row.lon is not None else None
                # A coordinate source's own oblast label wins over reverse
                # geocoding; the pin may legitimately sit near a border.
                if zone:
                    metadata.setdefault("district", zone["district"])
                    metadata.setdefault("geo_source", True)
                    if not metadata.get("locations"):
                        metadata["locations"] = [{
                            "type": "district", "name": zone["district"] or zone["region"],
                            "district": zone["district"], "region": region,
                            "lat": row.lat, "lon": row.lon,
                        }]
                    row.metadata_ = metadata
                    changed += 1
                continue
            lowered = normalize_text(raw)
            ua_source = (
                "uavradar" in (row.source or "").lower()
                or metadata.get("side") == "ua"
                or any(word in lowered for word in ("повітряна", "тривога", "тривог"))
            )
            prefer_country = "UA" if ua_source else None
            if ua_source:
                # A Ukrainian source wins over a stale Russian place label.
                region = ""
            localities = find_named_localities(raw)
            if localities:
                found_region = canonical_region(localities[0][0].region)
                if found_region and found_region != region:
                    region = found_region
                    row.region = region
                    row.country = country_for_region(region, row.country)
            district = None if ua_source else district_by_name(metadata.get("district", ""), region)
            if not district and not localities:
                district = find_district(raw, region, prefer_country=prefer_country)
            if ua_source and district:
                region = canonical_region(district.region)
                row.region = region
                row.country = "UA"
            city = find_city_in_text(raw, prefer_country or row.country) if not localities else None
            if not district and not localities and not city:
                continue
            locality = localities[0][0] if localities else None
            chosen = locality or district or city
            centre = RU_REGION_CENTRES.get(canonical_region(region))
            at_centre = (
                centre is None
                or row.lat is None
                or row.lon is None
                or (abs(row.lat - centre[0]) < 0.02 and abs(row.lon - centre[1]) < 0.02)
            )
            zone_now = reverse_geocode(row.lat, row.lon) if (
                row.lat is not None and row.lon is not None
            ) else None
            wrong_zone = bool(
                zone_now and region
                and canonical_region(zone_now["region"]) != canonical_region(region)
                and "море" not in region.lower()
            )
            if ua_source or localities or wrong_zone:
                # A locality/district named in the text, or coordinates that
                # fall in another oblast entirely, must be corrected.
                at_centre = True
            if not ua_source and not localities and not at_centre and (
                abs(row.lat - chosen.lat) > 1.5 or abs(row.lon - chosen.lon) > 1.5
            ):
                continue
            if locality:
                district_name = locality.district
            elif district:
                district_name = district.name
            else:
                district_name = ""
            metadata["district"] = district_name
            locations = find_locations(raw, region, prefer_country=prefer_country)
            if city and not any(item["name"] == city.name for item in locations):
                locations.insert(0, {
                    "type": "locality", "name": city.name,
                    "district": district_name, "region": region or city.country,
                    "lat": city.lat, "lon": city.lon,
                })
            metadata["locations"] = locations
            if "в тыл" in lowered:
                from .nlp.extractor import _bearing_between
                points = [
                    (item["lat"], item["lon"])
                    for item in locations
                    if isinstance(item.get("lat"), (int, float))
                    and isinstance(item.get("lon"), (int, float))
                ]
                metadata["direction_rear"] = True
                metadata.setdefault("direction_targets", [
                    {
                        "name": item.get("name", ""),
                        "lat": item["lat"],
                        "lon": item["lon"],
                    }
                    for item in locations
                    if isinstance(item.get("lat"), (int, float))
                    and isinstance(item.get("lon"), (int, float))
                ])
                if len(points) >= 2:
                    metadata["direction_deg"] = round(_bearing_between(points[0], points[-1]), 1)
            metadata["scope"] = "city" if (locality or city) and not district else "district"
            if at_centre:
                row.lat, row.lon = chosen.lat, chosen.lon
                # The message ledger is authoritative for `updated_at`: keep
                # its coordinates in sync, otherwise the next report would
                # pull the event back to the old region centre.
                db.execute(
                    update(EventMessageRow)
                    .where(EventMessageRow.event_id == row.id)
                    .values(lat=chosen.lat, lon=chosen.lon),
                )
            row.scope = metadata["scope"]
            row.metadata_ = metadata
            changed += 1
        if changed:
            db.commit()
            logger.info("re-geocoded %d local events", changed)


def _enforce_message_identity() -> None:
    """Backfill, clean historical duplicates and lock message identity in DB."""
    from .normalization import report_key

    with engine.begin() as connection:
        rows = connection.execute(text(
            "SELECT id, event_id, source, COALESCE(external_id, ''), "
            "COALESCE(raw_text, ''), COALESCE(region, ''), COALESCE(country, '') "
            "FROM event_messages WHERE message_key IS NULL OR message_key = ''"
        )).fetchall()
        for row_id, event_id, source, external_id, raw_text, region, country in rows:
            basis = report_key(source, external_id, raw_text, region, country)
            key = hashlib.sha256(f"{event_id}|{basis}".encode("utf-8")).hexdigest()
            connection.execute(
                text("UPDATE event_messages SET message_key = :key WHERE id = :id"),
                {"key": key, "id": row_id},
            )
        connection.execute(text(
            "DELETE FROM event_messages WHERE id NOT IN "
            "(SELECT MIN(id) FROM event_messages GROUP BY event_id, message_key)"
        ))
        connection.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_event_messages_identity "
            "ON event_messages(event_id, message_key)"
        ))
