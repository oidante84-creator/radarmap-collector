"""Pure normalization helpers: turn a RawEvent into a fully-formed Event."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone

from .lifetime import ttl_minutes
from .nlp.routes import ROUTE_COLOR, is_route_alert, route_geometry
from .nlp.gazetteer import (
    RU_REGION_CENTRES,
    canonical_region,
    country_for_region,
    find_regions_in_text,
    geocode_point,
    locality_for_raion_ref,
    region_centre,
    resolve_direction_targets,
    reverse_geocode,
)
from .schemas import Country, Event, EventStatus, EventType, RawEvent

TYPE_TITLES = {
    "air_raid_alert": "Воздушная тревога",
    "uav_sighting": "БПЛА",
    "missile_threat": "Ракетная опасность",
    "air_defense": "Работа ПВО",
    "strike": "Прилёт / удар",
    "other": "Событие",
}

SUBTYPE_TITLES = {
    "shahed": "Шахед",
    "reconnaissance": "Разведывательный БПЛА",
    "fpv": "FPV-дрон",
    "cruise_missile": "Крылатая ракета",
    "ballistic": "Баллистическая ракета",
    "kab": "КАБ",
    "balloon": "МВШ",
    "artillery": "Артобстрел",
    "airport_closed": "Аэропорт закрыт",
    "bridge_closed": "Перекрытие движения",
    "unknown": "",
}


# These sources publish real coordinates; text-based geocoding must never
# override them when a locality name is ambiguous (e.g. Нововасилівка).
COORD_SOURCES = (
    "neptun.in.ua", "nasa_firms", "radar-map.ru", "alerts.com.ua",
    "tzevaadom", "israel", "radar-russia.ru",
)


def source_has_coords(source: str) -> bool:
    lowered = source.lower()
    return any(name in lowered for name in COORD_SOURCES)


_LIST_SPLIT_RE = re.compile(
    r"[,;]|\s+(?:в направлении|у напрямку|и далее|далее|та|і|и|and)\s+",
    re.IGNORECASE,
)


def _additional_locations(text: str, region: str, country: Country) -> list[dict]:
    """Resolve every locality named in a listing/direction report."""
    if not text or not region:
        return []
    from .nlp.gazetteer import find_settlement
    found: list[dict] = []
    for part in _LIST_SPLIT_RE.split(text):
        words = re.findall(r"[А-Яа-яІіЇїЄєҐґA-Za-z\-]{5,}", part)
        for size in (2, 1):
            for index in range(len(words) - size + 1):
                name = " ".join(words[index:index + size])
                settlement = find_settlement(name, region, country.value, fuzzy=True)
                if settlement is None:
                    continue
                item = {
                    "type": "locality", "name": settlement.name,
                    "district": "", "region": settlement.region or region,
                    "lat": settlement.lat, "lon": settlement.lon,
                }
                # Merge points within ~1 km (spelling variants of one village).
                if any(haversine_km(item["lat"], item["lon"], x["lat"], x["lon"]) < 1
                       for x in found):
                    continue
                found.append(item)
                break
    # Drop distant fuzzy-only matches that cannot belong to the same cluster
    # of localities named in one message.
    if len(found) > 1:
        close = [
            item for item in found
            if any(haversine_km(item["lat"], item["lon"], other["lat"], other["lon"]) < 60
                   for other in found if other is not item)
        ]
        if close:
            found = close
    return found


def to_utc(value: datetime) -> datetime:
    """Return an aware UTC datetime (SQLite drops offsets, so normalize first)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def normalize(raw: RawEvent) -> Event:
    """Validate, enrich and assign identity to a raw event."""
    now = datetime.now(timezone.utc)
    timestamp = to_utc(raw.timestamp) if raw.timestamp else now

    lat, lon, geometry = raw.lat, raw.lon, raw.geometry
    if geometry is not None and geometry.type == "Point" and len(geometry.coordinates) == 2:
        lon, lat = float(geometry.coordinates[0]), float(geometry.coordinates[1])

    if lat is not None and not -90 <= lat <= 90:
        raise ValueError(f"invalid latitude: {lat}")
    if lon is not None and not -180 <= lon <= 180:
        raise ValueError(f"invalid longitude: {lon}")

    subtype_title = SUBTYPE_TITLES.get(raw.subtype.value, "")
    base_title = subtype_title or TYPE_TITLES.get(raw.event_type.value, "Событие")
    region = raw.region.strip()
    scope = raw.metadata.get("scope") or (
        "district" if "район" in region.lower() or (raw.lat is not None and raw.lon is not None)
        else "oblast"
    )
    country = Country(country_for_region(region, raw.country.value))
    metadata = dict(raw.metadata)
    if lat is None and lon is None and geometry is None:
        # Highway/route reports often name no settlement. Keep the source
        # wording in the feed, but never draw a marker at (0,0).
        metadata["no_map"] = True
        lat, lon = 0.0, 0.0
    # One report may name several territories ("Брянская, Курская,
    # Орловская области"). Keep all of them so every region is drawn.
    territories = find_regions_in_text(raw.raw_text or "", country.value, region)
    if territories and not metadata.get("regions"):
        metadata["regions"] = territories
    if source_has_coords(raw.source) and lat is not None and lon is not None:
        # Coordinates from the source are authoritative. Use the map's
        # polygons to resolve the real oblast/district, not an ambiguous
        # locality name that may exist in several regions.
        metadata["geo_source"] = True
        zone = reverse_geocode(lat, lon)
        if zone:
            looks_like_region = any(
                word in region.lower() for word in (
                    "область", "край", "республіка", "республика", "округ",
                )
            ) or region in RU_REGION_CENTRES
            if region and not looks_like_region:
                metadata["locality"] = region
            region = zone["region"]
            # Keep the source country label (UA/RU) even for disputed regions.
            if zone["district"]:
                metadata.setdefault("district", zone["district"])

    # Universal local-binding guardian for every source and every country:
    # a report naming localities, districts, raion references or direction
    # targets is bound to the exact settlement/territory coordinates, and every
    # named location gets its own entry for multiple markers/shading.
    if lat is not None and lon is not None and not metadata.get("no_map"):
        centre = region_centre(region)
        at_centre = centre is not None and (
            abs(lat - centre[0]) < 0.02 and abs(lon - centre[1]) < 0.02
        )
        targets = resolve_direction_targets(raw.raw_text or "", region)
        if not targets and metadata.get("direction_targets"):
            targets = [
                item for item in metadata["direction_targets"]
                if isinstance(item, dict) and item.get("lat") is not None
            ]
        if targets:
            metadata["direction_targets"] = targets
            metadata["direction_target"] = targets[0].get("name") or metadata.get("direction_target", "")
            metadata["direction_approximate"] = bool(targets[0].get("approximate"))
            metadata["target_lat"] = targets[0]["lat"]
            metadata["target_lon"] = targets[0]["lon"]
            first = targets[0]
            inside = not region or canonical_region(first.get("region") or region) == canonical_region(region)
            if inside and (at_centre or not first.get("approximate")):
                lat, lon = float(first["lat"]), float(first["lon"])
            merged = list(metadata.get("locations") or [])
            seen_pts = {(round(float(x.get("lat") or 0), 3), round(float(x.get("lon") or 0), 3))
                        for x in merged if isinstance(x, dict) and x.get("lat") is not None}
            for item in targets:
                location = {
                    "type": "locality", "name": item.get("name") or "",
                    "district": item.get("district") or "",
                    "region": item.get("region") or region,
                    "lat": float(item["lat"]), "lon": float(item["lon"]),
                }
                point = (round(location["lat"], 3), round(location["lon"], 3))
                if point not in seen_pts:
                    seen_pts.add(point)
                    merged.append(location)
            metadata["locations"] = merged
        else:
            named = (
                str(metadata.get("district") or "")
                or str(metadata.get("locality") or "")
            )
            place_ref = str(metadata.get("place_ref") or "")
            if named or place_ref.startswith("raion:"):
                point = None
                label = named
                if place_ref.startswith("raion:"):
                    city = locality_for_raion_ref(place_ref, canonical_region(region))
                    if city:
                        point = (city.lat, city.lon)
                        label = label or city.name
                if point is None and named:
                    point = geocode_point(named, region, country.value)
                if point is not None:
                    zone = reverse_geocode(point[0], point[1])
                    inside = not zone or canonical_region(zone["region"]) == canonical_region(region)
                    if inside:
                        move = at_centre and (
                            not source_has_coords(raw.source)
                            or place_ref.startswith("raion:")
                        )
                        if move and (abs(point[0] - lat) > 0.02 or abs(point[1] - lon) > 0.02):
                            lat, lon = point
                        if not metadata.get("locations") and label:
                            metadata["locations"] = [{
                                "type": "district", "name": label,
                                "district": label, "region": region,
                                "lat": point[0], "lon": point[1],
                            }]
        # Ensure every already-extracted location has real coordinates.
        locations = metadata.get("locations")
        if isinstance(locations, list) and locations:
            enriched = []
            for entry in locations:
                if not isinstance(entry, dict):
                    continue
                item = dict(entry)
                if item.get("lat") is None or item.get("lon") is None:
                    point = geocode_point(str(item.get("name") or ""), region, country.value)
                    if point:
                        item["lat"], item["lon"] = point
                if item.get("lat") is not None and item.get("lon") is not None:
                    enriched.append(item)
            if enriched:
                metadata["locations"] = enriched
        # Multi-location listings ("в направлении X, Y, Z") must produce a
        # marker/shading for every named locality, for all sources and countries.
        extra = _additional_locations(raw.raw_text or "", region, country)
        if extra:
            merged = list(metadata.get("locations") or [])
            seen = {(round(float(x.get("lat") or 0), 3), round(float(x.get("lon") or 0), 3))
                    for x in merged if isinstance(x, dict) and x.get("lat") is not None}
            for item in extra:
                key = (round(item["lat"], 3), round(item["lon"], 3))
                if key not in seen:
                    seen.add(key)
                    merged.append(item)
            metadata["locations"] = merged
        # Final dedup of near-identical spelling variants and distant outliers.
        locations = metadata.get("locations")
        if isinstance(locations, list) and len(locations) > 1:
            unique: list[dict] = []
            for item in locations:
                if not isinstance(item, dict) or item.get("lat") is None:
                    continue
                if any(haversine_km(item["lat"], item["lon"], x["lat"], x["lon"]) < 1
                       for x in unique):
                    continue
                unique.append(item)
            if len(unique) > 1:
                clustered = [
                    item for item in unique
                    if any(haversine_km(item["lat"], item["lon"], other["lat"], other["lon"]) < 60
                           for other in unique if other is not item)
                ]
                if clustered:
                    unique = clustered
            metadata["locations"] = unique

    route_event_type = raw.event_type
    if is_route_alert(raw.raw_text or "", metadata) and not metadata.get("no_map"):
        line = route_geometry(raw.raw_text or "", region)
        if line:
            metadata["route_line"] = {
                "name": line["name"], "coords": line["coords"], "color": ROUTE_COLOR,
            }
            if route_event_type == EventType.OTHER and not metadata.get("chain_type"):
                route_event_type = EventType.AIR_RAID_ALERT
                metadata["chain_type"] = "uav_area_alert"
            # Place the danger/alert icon on the route segment inside the
            # declared region (midpoint when the corridor spans several areas).
            zone = canonical_region(region) if region else ""
            inside = [
                point for point in line["coords"]
                if (z := reverse_geocode(point[0], point[1]))
                and (not zone or canonical_region(z["region"]) == zone)
            ] or line["coords"]
            mid = inside[len(inside) // 2]
            lat, lon = float(mid[0]), float(mid[1])

    title = f"{base_title} — {region}" if region else base_title

    # Lifetime depends on the icon kind, not on the source country.
    # Cancellations are handled by the message ledger, not by a timer.
    fade = raw.metadata.get("fade") or (
        "timeout" if raw.event_type in {EventType.UAV_SIGHTING, EventType.AIR_DEFENSE}
        else "explicit"
    )
    ttl = ttl_minutes(
        raw.event_type.value, raw.subtype.value,
        str(raw.metadata.get("chain_type") or ""), raw.confidence,
        raw.source, raw.metadata, raw.metadata.get("fade_ttl"), raw.raw_text or "",
    )
    expires_at = None
    if not raw.metadata.get("cancellation") and ttl > 0:
        expires_at = timestamp + timedelta(minutes=ttl)

    payload = raw.model_dump(exclude={
        "timestamp", "lat", "lon", "geometry", "region", "country", "scope", "metadata",
    })
    payload["event_type"] = route_event_type
    return Event(
        **payload,
        metadata=metadata,
        timestamp=timestamp,
        scope=scope,
        country=country,
        status=EventStatus.ACTIVE,
        expires_at=expires_at,
        lat=lat,
        lon=lon,
        geometry=geometry,
        region=region,
        title=title,
    )


def report_key(
    source: str,
    external_id: str = "",
    raw_text: str = "",
    region: str = "",
    country: str = "",
) -> str:
    """Stable identity of one source report, used to load only new messages.

    Many sources do not expose a message id (all-clear reports, HTML feeds), so
    fall back to the normalized text plus its geozone. The source is always part
    of the key: two sources reporting the same incident are two distinct reports
    and must both be kept. The timestamp is deliberately excluded — relative
    timestamps drift between polls and would make every report look new.
    """
    identity = (external_id or "").strip()
    if not identity:
        identity = "|".join(
            [
                (region or "").strip().lower(),
                " ".join((raw_text or "").split()).lower(),
            ]
        )
    return "|".join([source, identity, (country or "").strip().lower()])


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two points in kilometres."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))
