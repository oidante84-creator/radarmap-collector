"""Pure normalization helpers: turn a RawEvent into a fully-formed Event."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .lifetime import ttl_minutes
from .nlp.extractor import informational_flags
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
from .schemas import Country, Event, EventStatus, EventSubtype, EventType, RawEvent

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
    "bek": "БЭК",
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


def _region_noise(name: str, regions: list[str]) -> bool:
    """True when a 'locality' is really an oblast/region name or its centre."""
    from .nlp.gazetteer import canonical_region, normalize_text
    n = normalize_text(name or "")
    if len(n) < 4:
        return True
    for item in regions:
        base = normalize_text(canonical_region(item).split(" область")[0].split(" край")[0])
        if len(base) >= 5 and (n in base or base in n):
            return True
    return False


def _additional_locations(text: str, region: str, country: Country) -> list[dict]:
    """Resolve every locality named in a listing/direction report."""
    if not text or not region:
        return []
    from .nlp.gazetteer import find_explicit_regions, find_settlement, canonical_region, normalize_text, RU_REGION_CENTRES, country_for_region
    regions = list(find_explicit_regions(text)) + ([region] if region else [])
    cleaned = text
    for name in set(regions):
        if len(name) >= 5:
            cleaned = re.sub(re.escape(name), " ", cleaned, flags=re.IGNORECASE)
    # Strip oblast adjectives in either language so their stems cannot
    # accidentally match a historic city alias (Запорізька → Александровск).
    cleaned = re.sub(
        r"\b[А-Яа-яІіЇїЄєҐґ\-]+(?:ская|ский|ська|ський|ські|зька|зький|зькі|ської|ского)"
        r"\s+(?:область|області|край)\b",
        " ", cleaned, flags=re.IGNORECASE,
    )
    # Build set of region centre names for noise filtering.
    region_centres = set()
    if region:
        rc = canonical_region(region)
        if rc:
            base = rc.split(" область")[0].split(" край")[0]
            if base:
                region_centres.add(normalize_text(base))
    for rname in regions:
        rc = canonical_region(rname)
        if rc:
            base = rc.split(" область")[0].split(" край")[0]
            if base:
                region_centres.add(normalize_text(base))
    found: list[dict] = []
    for part in _LIST_SPLIT_RE.split(cleaned):
        words = re.findall(r"[А-Яа-яІіЇїЄєҐґA-Za-z\-]{5,}", part)
        for size in (2, 1):
            for index in range(len(words) - size + 1):
                name = " ".join(words[index:index + size])
                settlement = find_settlement(name, region, country.value)
                if settlement is None:
                    continue
                # Filter out region centres that are mistaken for localities.
                # Check against known region centres (e.g. "Днепр" for "Днепропетровская область").
                settl_norm = normalize_text(settlement.name)
                if settl_norm in region_centres:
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


_NEARBY_RE = re.compile(
    r"и\s+близлежащ|и\s+ближайш|и\s+прилегающ|и\s+окрестност|"
    r"та\s+прилегл|з\s+навколишн|в\s+окрестностях",
    re.IGNORECASE,
)
_DISTRICT_DATA: tuple[dict, dict] | None = None


def _district_data() -> tuple[dict, dict]:
    """Load district centres and polygons once, keyed by (name, region)."""
    global _DISTRICT_DATA
    if _DISTRICT_DATA is not None:
        return _DISTRICT_DATA
    base = Path(__file__).resolve().parent / "data"
    centres: dict[tuple[str, str], dict] = {}
    polygons: dict[tuple[str, str], dict] = {}
    try:
        for item in json.loads((base / "districts.json").read_text(encoding="utf-8")):
            centres[(item["name"], item["region"])] = item
        for item in json.loads((base / "district_geometry.json").read_text(encoding="utf-8")):
            polygons[(item["n"], item["r"])] = item
    except (OSError, ValueError, KeyError):
        pass
    _DISTRICT_DATA = (centres, polygons)
    return _DISTRICT_DATA


def _point_in_ring(lat: float, lon: float, ring: list[list[float]]) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][1], ring[i][0]
        xj, yj = ring[j][1], ring[j][0]
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _poly_distance(a: dict, b: dict) -> float:
    """Approximate minimum km distance between two district polygons."""
    ba, bb = a["b"], b["b"]
    if ba[2] < bb[0] or bb[2] < ba[0] or ba[3] < bb[1] or bb[3] < ba[1]:
        return 999.0
    kx = math.cos(math.radians((a["b"][0] + a["b"][2]) / 2))
    best = 999.0
    for first, second in ((a["p"], b["p"]), (b["p"], a["p"])):
        for pt in first:
            px, py = pt[1] * kx, pt[0]
            for i in range(len(second)):
                a0, b0 = second[i], second[(i + 1) % len(second)]
                ax, ay = a0[1] * kx, a0[0]
                bx, by = b0[1] * kx, b0[0]
                dx, dy = bx - ax, by - ay
                norm = dx * dx + dy * dy
                t = 0.0 if norm == 0 else max(0.0, min(1.0,
                    ((px - ax) * dx + (py - ay) * dy) / norm))
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy)) * 111.32
                if d < best:
                    best = d
                    if best < 0.2:
                        return best
    return best


def _nearby_district_locations(
    text: str, region: str, lat: float | None, lon: float | None,
    existing: list[dict],
) -> list[dict]:
    """«Город и близлежащие»: the named place plus settlements of adjacent districts."""
    if not _NEARBY_RE.search(text or ""):
        return []
    centres, polygons = _district_data()
    if not polygons:
        return []
    anchor = None
    for item in existing:
        if isinstance(item, dict) and item.get("lat") is not None and item.get("lon") is not None:
            anchor = (float(item["lat"]), float(item["lon"]))
            break
    if anchor is None and lat is not None and lon is not None:
        anchor = (float(lat), float(lon))
    if anchor is None:
        return []
    region_key = canonical_region(region) if region else ""
    same_region = [p for p in polygons.values() if not region_key
                   or canonical_region(p["r"]) == region_key]
    if not same_region:
        return []
    home = next(
        (p for p in same_region
         if p["b"][0] <= anchor[0] <= p["b"][2] and p["b"][1] <= anchor[1] <= p["b"][3]
         and _point_in_ring(anchor[0], anchor[1], p["p"])),
        None,
    )
    if home is None:
        home = min(
            same_region,
            key=lambda p: haversine_km(
                anchor[0], anchor[1],
                (p["b"][0] + p["b"][2]) / 2, (p["b"][1] + p["b"][3]) / 2,
            ),
        )
    found: list[dict] = []
    for other in same_region:
        if other is home:
            continue
        if _poly_distance(home, other) > 5.0:
            continue
        key = (other["n"], other["r"])
        centre = centres.get(key)
        if centre is None:
            continue
        found.append({
            "type": "district", "name": other["n"], "district": other["n"],
            "region": other["r"], "lat": float(centre["lat"]), "lon": float(centre["lon"]),
        })
    # Adjacent districts only — no route lines, no distant regional noise.
    return found[:14]


# Coastal anchors (lat, lon) in the Black Sea / Sea of Azov where БЭК reports
# occur. Used to place a maritime БЭК icon in water near the named locations.
SEA_ANCHORS: tuple[tuple[str, str, float, float], ...] = (
    ("керч|крымск.*мост|керченск", "Керченский пролив / Крымский мост", 45.295, 36.555),
    ("керч", "Чёрное море у Керчи", 45.270, 36.430),
    ("феодоси", "Чёрное море у Феодосии", 44.985, 35.390),
    ("судак", "Чёрное море у Судака", 44.380, 35.800),
    ("алушт|ялт", "Чёрное море у Алушты", 44.390, 34.260),
    ("севастопол", "Чёрное море у Севастополя", 44.500, 33.450),
    ("евпатори", "Чёрное море у Евпатории", 45.120, 33.180),
    ("тарханкут|черноморск", "Чёрное море у Тарханкута", 45.350, 32.450),
    ("керч|азов", "Азовское море у Керчи", 45.430, 36.680),
    ("бердянск", "Азовское море у Бердянска", 46.660, 36.760),
    ("мариупол", "Азовское море у Мариуполя", 47.040, 37.640),
    ("анап", "Чёрное море у Анапы", 44.980, 37.250),
    ("новороссийск", "Чёрное море у Новороссийска", 44.680, 37.720),
    ("геленджик", "Чёрное море у Геленджика", 44.520, 38.000),
    ("туапс", "Чёрное море у Туапсе", 44.080, 39.020),
    ("одесс|одісс", "Чёрное море у Одессы", 46.400, 30.650),
)


def _bek_sea_point(
    text: str, lat: float | None, lon: float | None, locations: list[dict],
) -> tuple[float, float] | None:
    """Place a БЭК marker on water near the locations named in the message."""
    refs: list[tuple[float, float]] = []
    for item in locations:
        if isinstance(item, dict) and item.get("lat") is not None and item.get("lon") is not None:
            refs.append((float(item["lat"]), float(item["lon"])))
    if lat is not None and lon is not None and not refs:
        refs.append((float(lat), float(lon)))
    if not refs:
        return None
    lowered = (text or "").lower()
    best, best_score = None, -1.0
    for keywords, _, sea_lat, sea_lon in SEA_ANCHORS:
        score = 0.0
        near = False
        for ref_lat, ref_lon in refs:
            d = haversine_km(ref_lat, ref_lon, sea_lat, sea_lon)
            if d <= 65:
                near = True
                score += max(0.0, 1.0 - d / 65.0)
        if near and re.search(keywords, lowered):
            score += 5.0
        if near and score > best_score:
            best_score, best = score, (sea_lat, sea_lon)
    return best


def _exact_locality(text: str, region: str, country: Country,
                    near: tuple[float, float] | None = None):
    """Strictly resolve a settlement whose name literally appears in the text."""
    from .nlp.gazetteer import (
        Locality, find_explicit_regions, phonetic_key, same_region, _settlement_index,
    )
    if not text:
        return None
    text_regions = list(find_explicit_regions(text))
    _, by_stem = _settlement_index()
    phonetic_index = by_stem.get("__phonetic__", {})
    best = None
    best_rank = None
    for word in re.findall(r"[А-Яа-яІіЇїЄєҐґA-Za-z][А-Яа-яІіЇїЄєҐґA-Za-z\-]{2,}", text):
        # Only capitalized proper nouns; skip region adjectives and common
        # nouns («атаки» happened to match a village in Moldova).
        if not word[0].isupper():
            continue
        if re.search(
            r"щина|област|край|республ|район|плавн|заповідник|пам'ятник|"
            r"ская|ська|зька|ский|ський|зький|ской|атаки|вибух|удар",
            word, re.IGNORECASE,
        ):
            continue
        pk = phonetic_key(word)
        for entry in phonetic_index.get(pk, ()):
            alias_keys = [phonetic_key(alias) for alias in entry["n"]]
            if pk not in alias_keys:
                continue
            entry_region = entry.get("r") or ""
            in_declared = same_region(entry_region, region) if region else False
            in_text = any(same_region(entry_region, tr) for tr in text_regions)
            # Region match in the message wins, then exact primary name,
            # then population (larger town over same-named small village).
            dist = haversine_km(near[0], near[1], float(entry["y"]), float(entry["x"])) if near else 999.0
            # When several same-named villages share a region, prefer curated
            # coordinates, then population, then proximity to the radar point.
            rank = (0 if in_text else 1, 0 if in_declared else 1,
                    0 if pk == alias_keys[0] else 1,
                    0 if entry.get("_curated") else 1,
                    round(dist / 25.0),
                    -int(entry.get("p") or 0))
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best = Locality(
                    entry["n"][0], tuple(entry["n"]), entry_region, "",
                    float(entry["y"]), float(entry["x"]),
                )
    return best


def to_utc(value: datetime) -> datetime:
    """Return an aware UTC datetime (SQLite drops offsets, so normalize first)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def normalize(raw: RawEvent) -> Event:
    """Validate, enrich and assign identity to a raw event."""
    from .nlp.gazetteer import geocode_point, canonical_region
    now = datetime.now(timezone.utc)
    timestamp = to_utc(raw.timestamp) if raw.timestamp else now
    lat, lon, geometry = raw.lat, raw.lon, raw.geometry
    region = raw.region.strip()
    metadata = dict(raw.metadata) if raw.metadata else {}
    if geometry is not None and geometry.type == "Point" and len(geometry.coordinates) == 2:
        lon, lat = float(geometry.coordinates[0]), float(geometry.coordinates[1])

    # Universal informational guard for every ingestor/source/country: long
    # news, utility reports and retrospective mentions of past strikes stay in
    # the feed only and never produce a threat icon, shading or route line.
    info_only, info_clear = informational_flags(raw.raw_text or "")
    if info_only:
        meta = dict(metadata)
        meta.update({"informational": True, "feed_only": True})
        if info_clear:
            meta["clear_region"] = True
        if not (raw.event_type == EventType.MARITIME and raw.subtype == EventSubtype.BEK):
            meta["no_map"] = True
        return Event(
            **raw.model_dump(exclude={
                "timestamp", "lat", "lon", "geometry", "region", "country", "scope",
                "metadata", "event_type", "subtype",
            }),
            event_type=EventType.OTHER,
            subtype=EventSubtype.UNKNOWN,
            lat=lat, lon=lon,
            region=region,
            country=Country(country_for_region(region, raw.country.value)),
            scope=raw.metadata.get("scope", "oblast"),
            metadata=meta,
            timestamp=timestamp,
            status=EventStatus.ACTIVE,
            expires_at=None,
        )

    if lat is not None and not -90 <= lat <= 90:
        raise ValueError(f"invalid latitude: {lat}")
    if lon is not None and not -180 <= lon <= 180:
        raise ValueError(f"invalid longitude: {lon}")

    subtype_title = SUBTYPE_TITLES.get(raw.subtype.value, "")
    base_title = subtype_title or TYPE_TITLES.get(raw.event_type.value, "Событие")
    country = raw.country
    scope = raw.metadata.get("scope", "oblast")

    # If lat/lon are still unassigned but metadata has locations with coordinates,
    # use the first location's coordinates (this handles multi-locality messages
    # where extract_event sets lat/lon=None but preserves locations in metadata).
    if lat is None and lon is None and geometry is None:
        locations = metadata.get("locations") or []
        for loc in locations:
            if isinstance(loc, dict) and loc.get("lat") is not None and loc.get("lon") is not None:
                lat, lon = float(loc["lat"]), float(loc["lon"])
                break
        if lat is None or lon is None:
            # Maritime/BЭK threats: do not set no_map, marker on water
            if raw.event_type == EventType.MARITIME and raw.subtype == EventSubtype.BEK:
                # Maritime threat: keep lat/lon as 0.0 but do not set no_map
                # The UI will handle placing the marker on water based on coastline text
                lat, lon = 0.0, 0.0
            else:
                # No usable location coords: keep (0,0) but flag no_map so the UI
                # knows not to draw a marker there.
                metadata["no_map"] = True
                lat, lon = 0.0, 0.0
    # One report may name several territories ("Брянская, Курская,
    # Орловская область"). Keep all of them so every region is drawn.


    territories = find_regions_in_text(raw.raw_text or "", raw.country.value, region)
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

    # A named settlement in the text wins over a coarse radar point that may
    # sit over a nearby nature reserve, river or road (e.g. «Nikopol» must not
    # land in «Никопольские плавни»). Direction reports keep their origin point.
    exact = _exact_locality(raw.raw_text or "", region, raw.country, (lat, lon))
    if (exact is not None and lat is not None and lon is not None
            and not metadata.get("direction_report")
            and haversine_km(lat, lon, exact.lat, exact.lon) > 2):
        lat, lon = float(exact.lat), float(exact.lon)
        metadata["snapped_to_locality"] = exact.name

    # Universal local-binding guardian for every source and every country:
    # a report naming localities, districts, raion references or direction
    # targets is bound to the exact settlement/territory coordinates, and every
    # named location gets its own entry for multiple markers/shading.
    if lat is not None and lon is not None and not metadata.get("no_map"):
        centre = region_centre(region)
        at_centre = centre is not None and (
            abs(lat - centre[0]) < 0.02 and abs(lon - centre[1]) < 0.02
        )
        from .nlp.gazetteer import canonical_region, find_explicit_regions, same_region
        region_names = set(find_explicit_regions(raw.raw_text or ""))
        if region:
            region_names.add(region)
            region_names.add(canonical_region(region))
        region_name_keys = {canonical_region(name) for name in region_names}

        def is_actual_target(item) -> bool:
            """A direction target must be a locality, not an oblast/region label."""
            if not isinstance(item, dict) or item.get("lat") is None:
                return False
            name = str(item.get("name") or "")
            return canonical_region(name) not in region_name_keys and not _region_noise(name, list(region_names))

        targets = [
            item for item in resolve_direction_targets(raw.raw_text or "", region)
            if is_actual_target(item)
        ]
        if not targets and metadata.get("direction_targets"):
            targets = [
                item for item in metadata["direction_targets"]
                if is_actual_target(item)
            ]
        if targets:
            metadata["direction_targets"] = targets
            metadata["direction_target"] = targets[0].get("name") or metadata.get("direction_target", "")
            metadata["direction_approximate"] = bool(targets[0].get("approximate"))
            metadata["target_lat"] = targets[0]["lat"]
            metadata["target_lon"] = targets[0]["lon"]
            first = targets[0]
            inside = not region or same_region(first.get("region") or region, region)
            # Only snap onto a direction target when no exact named locality
            # was already resolved from the message.
            exact_locality = any(
                isinstance(loc, dict)
                and loc.get("type") == "locality"
                and loc.get("lat") is not None
                and haversine_km(lat, lon, float(loc["lat"]), float(loc["lon"])) < 1
                for loc in (metadata.get("locations") or [])
            )
            if inside and (at_centre or not first.get("approximate")) and not exact_locality:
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
                    from .nlp.gazetteer import locality_for_raion_ref, canonical_region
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
                from .nlp.gazetteer import geocode_point
                point = geocode_point(str(item.get("name") or ""), region, country.value)
                if point:
                    item["lat"], item["lon"] = point
            if item.get("lat") is not None and item.get("lon") is not None:
                enriched.append(item)
        if enriched:
            metadata["locations"] = enriched
    # Multi-location listings ("в направлении X, Y, Z") must produce a
    # marker/shading for every named locality, for all sources and countries.
    extra = _additional_locations(raw.raw_text or "", region, raw.country)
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
    # «Геленджик и близлежащие»: mark the named place and every settlement
    # whose district borders its district, without inventing route lines.
    nearby = _nearby_district_locations(
        raw.raw_text or "", region, lat, lon,
        list(metadata.get("locations") or []),
    )
    if nearby:
        merged = list(metadata.get("locations") or [])
        seen = {(round(float(x.get("lat") or 0), 3), round(float(x.get("lon") or 0), 3))
                for x in merged if isinstance(x, dict) and x.get("lat") is not None}
        for item in nearby:
            key = (round(item["lat"], 3), round(item["lon"], 3))
            if key not in seen:
                seen.add(key)
                merged.append(item)
        metadata["locations"] = merged
    # Final cleanup: drop oblast/region names mistaken for localities,
    # merge spelling variants, and snap a single named village onto its
    # exact coordinates (no duplicate icons offset from the settlement).
    from .nlp.gazetteer import find_explicit_regions, phonetic_key, same_region
    mentioned_regions = list(find_explicit_regions(raw.raw_text or ""))
    if region:
        mentioned_regions.append(region)
    locations = metadata.get("locations")
    if isinstance(locations, list) and locations:
        # When several gazetteer entries share a name inside one oblast
        # (e.g. «Піски (Запоріжжя)»), prefer the one nearest the event's
        # primary coordinates so a distant same-named village is not added.
        locations = sorted(
            locations,
            key=lambda item: haversine_km(
                lat, lon, float(item["lat"]), float(item["lon"])
            ) if isinstance(item, dict) and item.get("lat") is not None else 1e9,
        )
        unique: list[dict] = []
        for item in locations:
            if not isinstance(item, dict) or item.get("lat") is None:
                continue
            if _region_noise(str(item.get("name") or ""), mentioned_regions):
                continue
            if any(
                haversine_km(item["lat"], item["lon"], x["lat"], x["lon"]) < 1
                or (
                    haversine_km(item["lat"], item["lon"], x["lat"], x["lon"]) < 200
                    and phonetic_key(str(item.get("name") or ""))
                    == phonetic_key(str(x.get("name") or ""))
                    and same_region(str(item.get("region") or ""), str(x.get("region") or ""))
                )
                for x in unique
            ):
                continue
            unique.append(item)
        # Drop alias-only matches that are not named in the message and lie far
        # from the primary coordinate (e.g. «Запорізька область» matching the
        # historic name «Александровск», or «Черноморское» matching «Істочне»).
        raw_key = phonetic_key(raw.raw_text or "")
        nearby_mode = bool(_NEARBY_RE.search(raw.raw_text or ""))
        target_keys = {
            (phonetic_key(str(t.get("name") or "")),
             round(float(t["lat"]), 2), round(float(t["lon"]), 2))
            for t in (metadata.get("direction_targets") or [])
            if isinstance(t, dict) and t.get("lat") is not None
        }
        unique = [
            item for item in unique
            if (nearby_mode and item.get("type") == "district")
            or haversine_km(item["lat"], item["lon"], lat, lon) < 60
            or (len(phonetic_key(str(item.get("name") or ""))) >= 5
                and phonetic_key(str(item.get("name") or "")) in raw_key)
            or (phonetic_key(str(item.get("name") or "")),
                round(float(item["lat"]), 2), round(float(item["lon"]), 2)) in target_keys
        ]
        # When exact localities are named, an unmentioned district centre
        # (e.g. «Чаплынский район» for «дорога Чаплынка - Новоалексеевка»)
        # must not add a stray icon offset from the reported places.
        if not nearby_mode and any(item.get("type") == "locality" for item in unique):
            unique = [
                item for item in unique
                if not (
                    item.get("type") == "district"
                    and re.search(r"район|округ|р-н", str(item.get("name") or ""), re.I)
                    and phonetic_key(str(item.get("name") or "")) not in raw_key
                )
            ]
        if len(unique) > 1:
            # The locality coinciding with the event's coordinates is the
            # primary named place: keep it first so its exact position wins.
            primary = next(
                (item for item in unique
                 if haversine_km(item["lat"], item["lon"], lat, lon) < 1),
                None,
            )
            if primary is not None:
                unique = [primary] + [item for item in unique if item is not primary]
        if (len(unique) == 1 and unique[0].get("type") == "locality"
                and not metadata.get("geo_source")):
            place = unique[0]
            if haversine_km(lat, lon, place["lat"], place["lon"]) < 30:
                lat, lon = float(place["lat"]), float(place["lon"])
                unique = []
        metadata["locations"] = unique

    is_bek = raw.event_type == EventType.MARITIME and raw.subtype == EventSubtype.BEK
    route_event_type = raw.event_type
    if not is_bek and is_route_alert(raw.raw_text or "", metadata) and not metadata.get("no_map"):
        line = route_geometry(raw.raw_text or "", region, raw.country.value, metadata)
        if line:
            metadata["route_line"] = {
                "name": line["name"], "coords": line["coords"], "color": ROUTE_COLOR,
            }
            if route_event_type == EventType.OTHER and not metadata.get("chain_type"):
                route_event_type = EventType.AIR_RAID_ALERT
                metadata["chain_type"] = "uav_area_alert"
            # Place the danger/alert icon on the route segment inside the
            # declared region (midpoint when the corridor spans several areas).
            local_places = [
                item for item in (metadata.get("locations") or [])
                if isinstance(item, dict) and item.get("type") == "locality"
                and item.get("lat") is not None
            ]
            if local_places:
                lat, lon = float(local_places[0]["lat"]), float(local_places[0]["lon"])
            else:
                zone = canonical_region(region) if region else ""
                inside = [
                    point for point in line["coords"]
                    if (z := reverse_geocode(point[0], point[1]))
                    and (not zone or canonical_region(z["region"]) == zone)
                ] or line["coords"]
                mid = inside[len(inside) // 2]
                lat, lon = float(mid[0]), float(mid[1])

    # БЭК is a surface maritime drone: place its icon on water near the
    # localities named in the report, never on the land settlement itself.
    if is_bek:
        refs = list(metadata.get("locations") or [])
        if not refs:
            # Short/fragmented source messages may only list locality names;
            # resolve them to find the adjacent sea area.
            from .nlp.gazetteer import find_named_localities
            for loc, _ in find_named_localities(raw.raw_text or "", region, limit=8):
                refs.append({
                    "name": loc.name, "lat": loc.lat, "lon": loc.lon,
                    "type": "locality", "region": loc.region, "district": "",
                })
            if not refs:
                for item in _additional_locations(raw.raw_text or "", region, raw.country):
                    refs.append(item)
        sea = _bek_sea_point(raw.raw_text or "", lat, lon, refs)
        if sea is None and refs:
            # Fallback: nearest sea anchor to any named coastal locality.
            sea = _bek_sea_point("", None, None, refs)
        if sea is not None:
            lat, lon = sea
            metadata["sea_point"] = {"lat": sea[0], "lon": sea[1]}
        # Never draw land locality/region markers for a БЭК report: the only
        # map icon is the БЭК itself in the coastal water.
        if refs:
            metadata["context_locations"] = refs
        metadata.pop("locations", None)
        metadata.pop("regions", None)
        metadata.pop("no_map", None)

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
