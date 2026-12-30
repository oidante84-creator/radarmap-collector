"""Small gazetteer of cities/oblast centres used for rule-based geocoding.

A production system would replace this with a full dataset of 30k+ localities
(Neptun-style) or Nominatim; this compact list keeps the prototype dependency-free.
Each entry: name variants, display region, country, lat, lon.
"""

from __future__ import annotations

import gzip
import json
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class Place:
    names: tuple[str, ...]
    region: str
    country: str
    lat: float
    lon: float


PLACES: tuple[Place, ...] = (
    # Ukraine
    Place(("киев", "кийв", "kyiv", "kiew"), "Киевская область / Киев", "UA", 50.4501, 30.5234),
    Place(("харьков", "харків", "kharkiv"), "Харьковская область", "UA", 49.9935, 36.2304),
    Place(("одесс", "одеса", "odesa", "odessa"), "Одесская область", "UA", 46.4825, 30.7233),
    Place(("днепр", "днепропетровск", "дніпро", "dnipro"), "Днепропетровская область", "UA", 48.4647, 35.0462),
    Place(("запорожье", "запоріжжя", "zaporizhzhia"), "Запорожская область", "UA", 47.8388, 35.1396),
    Place(("львов", "львів", "lviv"), "Львовская область", "UA", 49.8397, 24.0297),
    Place(("николаев", "миколаїв", "mykolaiv"), "Николаевская область", "UA", 46.9750, 31.9946),
    Place(("сумы", "sumy"), "Сумская область", "UA", 50.9077, 34.7981),
    Place(("чернигов", "чернігів", "chernihiv"), "Черниговская область", "UA", 51.4982, 31.2893),
    Place(("полтава", "poltava"), "Полтавская область", "UA", 49.5877, 34.5521),
    Place(("вінниця", "винница", "vinnytsia"), "Винницкая область", "UA", 49.2331, 28.4682),
    Place(("житомир", "житомир", "zhytomyr"), "Житомирская область", "UA", 50.2547, 28.6587),
    Place(("ивано-франковск", "івано-франківськ", "ivano-frankivsk"), "Ивано-Франковская область", "UA", 48.9226, 24.7111),
    Place(("тернополь", "тернопіль", "ternopil"), "Тернопольская область", "UA", 49.5686, 25.5851),
    Place(("луцк", "луцьк", "lutsk"), "Волынская область", "UA", 50.7472, 25.3254),
    Place(("ровно", "рівне", "rivne"), "Ровенская область", "UA", 50.6199, 26.2516),
    Place(("херсон", "kherson"), "Херсонская область", "UA", 46.6354, 32.6169),
    Place(("кривой рог", "кривий ріг", "kryvyi rih"), "Днепропетровская область", "UA", 47.9105, 33.3918),
    Place(("павлоград", "pavlohrad"), "Днепропетровская область", "UA", 48.7869, 35.6280),
    Place(("байконурка", "белогорка"), "Харьковская область", "UA", 49.8970, 36.2580),
    # Russia
    Place(("москва", "moscow"), "Москва", "RU", 55.7558, 37.6173),
    Place(("санкт-петербург", "петербург", "спб", "saint petersburg"), "Санкт-Петербург", "RU", 59.9311, 30.3609),
    Place(("белгород", "belgorod"), "Белгородская область", "RU", 50.5999, 36.5990),
    Place(("курск", "kursk"), "Курская область", "RU", 51.7304, 36.1926),
    Place(("воронеж", "voronezh"), "Воронежская область", "RU", 51.6720, 39.1843),
    Place(("брянск", "bryansk"), "Брянская область", "RU", 53.2431, 34.3632),
    Place(("смоленск", "smolensk"), "Смоленская область", "RU", 54.7144, 32.0450),
    Place(("тула", "tula"), "Тульская область", "RU", 54.1961, 37.6182),
    Place(("калуга", "kaluga"), "Калужская область", "RU", 54.5262, 36.2637),
    Place(("рязань", "ryazan"), "Рязанская область", "RU", 54.6269, 39.6916),
    Place(("нижний новгород", "nizhny novgorod"), "Нижегородская область", "RU", 56.3269, 44.0059),
    Place(("казань", "kazan"), "Татарстан", "RU", 55.7963, 49.1064),
    Place(("ростов-на-дону", "ростов", "rostov"), "Ростовская область", "RU", 47.2357, 39.7015),
    Place(("краснодар", "krasnodar"), "Краснодарский край", "RU", 45.0355, 38.9753),
    Place(("сочи", "sochi"), "Краснодарский край", "RU", 43.5855, 39.7231),
    Place(("саратов", "saratov"), "Саратовская область", "RU", 51.5336, 46.0343),
    Place(("волгоград", "volgograd"), "Волгоградская область", "RU", 48.7080, 44.5133),
    Place(("самара", "samara"), "Самарская область", "RU", 53.1959, 50.1002),
    Place(("екатеринбург", "yekaterinburg"), "Свердловская область", "RU", 56.8389, 60.6057),
    Place(("новосибирск", "novosibirsk"), "Новосибирская область", "RU", 55.0302, 82.9204),
    Place(("мурманск", "murmansk"), "Мурманская область", "RU", 68.9585, 33.0827),
    Place(("псков", "pskov"), "Псковская область", "RU", 57.8196, 28.3315),
    Place(("орёл", "орел", "orel"), "Орловская область", "RU", 52.9297, 36.0608),
    Place(("липецк", "lipetsk"), "Липецкая область", "RU", 52.6031, 39.5708),
    Place(("тамбов", "tambov"), "Тамбовская область", "RU", 52.7869, 41.4357),
    Place(("крым", "симферополь", "simferopol"), "Крым", "RU", 44.9521, 34.1024),
    Place(("севастополь", "sevastopol"), "Севастополь", "RU", 44.6166, 33.5254),
)


def normalize_text(text: str) -> str:
    return text.lower().replace("ё", "е").replace("і", "и").replace("ї", "и").replace("є", "е")


_WORD_PATTERNS: dict[tuple[str, bool], re.Pattern[str]] = {}


def _word_pattern(key: str, *, prefix: bool = False) -> re.Pattern[str]:
    """Whole-word (or word-prefix) matcher for an already normalized key."""
    cache_key = (key, prefix)
    pattern = _WORD_PATTERNS.get(cache_key)
    if pattern is None:
        suffix = "" if prefix else r"(?![\w])"
        pattern = re.compile(rf"(?<![\w]){re.escape(key)}{suffix}")
        _WORD_PATTERNS[cache_key] = pattern
    return pattern


def find_place(text: str) -> Place | None:
    lowered = normalize_text(text)
    best: Place | None = None
    best_len = 0
    for place in PLACES:
        for name in place.names:
            normalized_name = normalize_text(name)
            # "Краснодарское небо" is a hint, but "Брянская область" is a
            # region name and must not be mistaken for the city of Брянск.
            match = _word_pattern(normalized_name, prefix=True).search(lowered)
            if match and not _is_region_word(lowered, match.start()):
                if len(normalized_name) > best_len:
                    best, best_len = place, len(normalized_name)
    return best

# Approximate administrative centres of Russian regions. The radar APIs report
# threats by region name, so this table is used for point placement and for
# geocoding free-text reports that name a region rather than a city.
RU_REGION_CENTRES: dict[str, tuple[float, float]] = {
    "Кировоградская область": (48.51, 32.26),
    "Черкасская область": (49.44, 32.06),
    "Черновицкая область": (48.29, 25.94),
    "Закарпатская область": (48.62, 22.29),
    "Киев": (50.45, 30.52),
    "Хмельницкая область": (49.42, 26.99),
    "Алтайский край": (53.36, 83.77),
    "Амурская область": (50.29, 127.53),
    "Архангельская область": (64.54, 40.54),
    "Астраханская область": (46.35, 48.04),
    "Белгородская область": (50.60, 36.60),
    "Брянская область": (53.24, 34.36),
    "Владимирская область": (56.13, 40.41),
    "Волгоградская область": (48.71, 44.51),
    "Вологодская область": (59.22, 39.90),
    "Воронежская область": (51.67, 39.18),
    "Ивановская область": (57.02, 41.98),
    "Иркутская область": (52.29, 104.30),
    "Калининградская область": (54.71, 20.51),
    "Калужская область": (54.53, 36.26),
    "Камчатский край": (53.05, 158.65),
    "Кемеровская область": (55.35, 86.09),
    "Кировская область": (58.60, 49.66),
    "Костромская область": (57.77, 40.93),
    "Краснодарский край": (45.04, 38.98),
    "Красноярский край": (56.02, 92.87),
    "Курганская область": (55.44, 65.35),
    "Курская область": (51.73, 36.19),
    "Ленинградская область": (59.93, 30.34),
    "Липецкая область": (52.60, 39.57),
    "Магаданская область": (59.56, 150.81),
    "Москва": (55.76, 37.62),
    "Московская область": (55.76, 37.62),
    "Мурманская область": (68.96, 33.08),
    "Нижегородская область": (56.33, 44.01),
    "Новосибирская область": (55.03, 82.92),
    "Омская область": (54.99, 73.37),
    "Оренбургская область": (51.77, 55.09),
    "Орловская область": (52.93, 36.06),
    "Пензенская область": (53.20, 45.00),
    "Пермский край": (58.01, 56.25),
    "Приморский край": (43.12, 131.89),
    "Псковская область": (57.82, 28.33),
    "Ростовская область": (47.24, 39.70),
    "Рязанская область": (54.63, 39.69),
    "Самарская область": (53.20, 50.10),
    "Санкт-Петербург": (59.93, 30.36),
    "Саратовская область": (51.53, 46.03),
    "Свердловская область": (56.84, 60.61),
    "Смоленская область": (54.71, 32.05),
    "Ставропольский край": (45.13, 41.98),
    "Тамбовская область": (52.79, 41.44),
    "Татарстан": (55.80, 49.11),
    "Тверская область": (56.86, 35.91),
    "Томская область": (56.48, 84.95),
    "Тульская область": (54.20, 37.62),
    "Тюменская область": (57.15, 65.53),
    "Ульяновская область": (54.31, 48.40),
    "Хабаровский край": (48.48, 135.08),
    "Ханты-Мансийский автономный округ": (61.00, 69.00),
    "Челябинская область": (55.16, 61.40),
    "Черниговская область": (51.50, 31.29),
    "Чукотский автономный округ": (66.08, 177.35),
    "Ярославская область": (57.63, 39.87),
    "Автономная Республика Крым": (44.95, 34.10),
    "Республика Крым": (44.95, 34.10),
    "Севастополь": (44.62, 33.53),
    "Донецкая Народная Республика": (48.01, 37.80),
    "Луганская Народная Республика": (48.57, 39.30),
    "Запорожская область": (47.84, 35.14),
    "Херсонская область": (46.64, 32.62),
}

# Fill gaps from the city gazetteer so every known region has a centre.
for _place in PLACES:
    RU_REGION_CENTRES.setdefault(_place.region, (_place.lat, _place.lon))


REGION_ALIASES: dict[str, str] = {
    "днр": "Донецкая Народная Республика",
    "лнр": "Луганская Народная Республика",
    "kharkiv oblast": "Харьковская область",
    "харківська область": "Харьковская область",
    "odesa oblast": "Одесская область",
    "одесская область": "Одесская область",
    "kyiv oblast": "Киевская область",
    "кийвська область": "Киевская область",
    "киивська область": "Киевская область",
    "dnipropetrovsk oblast": "Днепропетровская область",
    "дніпропетровська область": "Днепропетровская область",
    "donetsk oblast": "Донецкая Народная Республика",
    "донецька область": "Донецкая Народная Республика",
    "luhansk oblast": "Луганская Народная Республика",
    "луганська область": "Луганская Народная Республика",
    "zaporizhzhia oblast": "Запорожская область",
    "запорізька область": "Запорожская область",
    "kherson oblast": "Херсонская область",
    "херсонська область": "Херсонская область",
    "mykolaiv oblast": "Николаевская область",
    "миколаївська область": "Николаевская область",
    "sumy oblast": "Сумская область",
    "сумська область": "Сумская область",
    "chernihiv oblast": "Черниговская область",
    "чернігівська область": "Черниговская область",
    "poltava oblast": "Полтавская область",
    "полтавська область": "Полтавская область",
    "vinnytsia oblast": "Винницкая область",
    "вінницька область": "Винницкая область",
    "lviv oblast": "Львовская область",
    "львівська область": "Львовская область",
    "rivne oblast": "Ровенская область",
    "рівненська область": "Ровенская область",
    "ivano-frankivsk oblast": "Ивано-Франковская область",
    "івано-франківська область": "Ивано-Франковская область",
    "ternopil oblast": "Тернопольская область",
    "тернопільська область": "Тернопольская область",
    "volyn oblast": "Волынская область",
    "волинська область": "Волынская область",
    "zakarpattia oblast": "Закарпатская область",
    "закарпатська область": "Закарпатская область",
    "kirovohrad oblast": "Кировоградская область",
    "кіровоградська область": "Кировоградская область",
    "zhytomyr oblast": "Житомирская область",
    "житомирська область": "Житомирская область",
    "chernivtsi oblast": "Черновицкая область",
    "чернівецька область": "Черновицкая область",
    "khmelnytskyi oblast": "Хмельницкая область",
    "хмельницька область": "Хмельницкая область",
    "cherkasy oblast": "Черкасская область",
    "черкаська область": "Черкасская область",
    "crimea": "Автономная Республика Крым",
    "автономна республіка крим": "Автономная Республика Крым",
    "sevastopol": "Севастополь",
    "севастополь": "Севастополь",
    "крым": "Республика Крым",
    "kiyiv": "Киев",
    # Ukrainian spelling with ї/і as published by neptun.in.ua.
    "київська область": "Киевская область",
    "одеська область": "Одесская область",
    "міколаївська область": "Николаевская область",
    # Crimean localities mentioned without the oblast word must still pin the
    # report to Crimea instead of same-named places on the mainland.
    "керченский полуостров": "Республика Крым",
    "керчь": "Республика Крым",
    "курортное": "Республика Крым",
    "глазовка": "Республика Крым",
    "мыс зюк": "Республика Крым",
}


_NORMALIZED_ALIASES = {normalize_text(alias): value for alias, value in REGION_ALIASES.items()}


_CRIMEA_NAMES = frozenset({"Республика Крым", "Автономная Республика Крым", "Крым"})


def same_region(left: str, right: str) -> bool:
    """True for identical or peninsula-equivalent region labels (UA/RU Крым)."""
    a, b = canonical_region(left or ""), canonical_region(right or "")
    if not a or not b:
        return True
    a_base, b_base = a.split(" / ")[0], b.split(" / ")[0]
    if a == b or a_base == b_base:
        return True
    return a in _CRIMEA_NAMES and b in _CRIMEA_NAMES


def canonical_region(name: str) -> str:
    """Unify region names from different languages into one canonical key."""
    key = normalize_text((name or "").strip())
    if not key:
        return ""
    if key in _NORMALIZED_ALIASES:
        return _NORMALIZED_ALIASES[key]
    # Prefer the base name of composite labels ("Киевская область / Киев")
    # so lowercase and Ukrainian spellings resolve to the same canonical key.
    for canonical in RU_REGION_CENTRES:
        if normalize_text(canonical.split(" / ")[0]) == key:
            return canonical.split(" / ")[0]
    for canonical in RU_REGION_CENTRES:
        if normalize_text(canonical) == key:
            return canonical
    # Source labels often use a declension ("Оперштаб Белгородской области").
    for canonical in RU_REGION_CENTRES:
        base = normalize_text(canonical)
        if base.endswith("ская область"):
            stem = base[:-len("ская область")]
            variants = {
                stem + suffix for suffix in (
                    "ской области", "скую область", "ской областью", "ской области",
                )
            }
        elif base.endswith("ский край"):
            stem = base[:-len("ский край")]
            variants = {
                stem + suffix for suffix in (
                    "ского края", "скому краю", "ским краем",
                )
            }
        elif base.endswith("ская республика"):
            stem = base[:-len("ская республика")]
            variants = {
                stem + suffix for suffix in (
                    "ской республики", "ской республике", "скую республику",
                )
            }
        else:
            continue
        if key in variants:
            return canonical
    return name.strip()


_DIRECTION_RE = re.compile(r"курсом на\s+([^;\n]+)", re.IGNORECASE)


def resolve_direction_target(text: str, source_region: str = "") -> dict | None:
    """Place a «курсом на X» report over a Ukrainian X, never a RU namesake.

    Returns lat/lon, region and resolved name, or None when the target cannot
    be resolved. A Ukrainian source oblast is the tie-breaker; if the target
    itself is unknown, the oblast centre is used and flagged as approximate.
    """
    match = _DIRECTION_RE.search(text or "")
    if not match:
        return None
    target = _TARGET_SPLIT_RE.split(match.group(1).split(".")[0])[0].strip(" ,.!?")
    if not target:
        return None
    src = canonical_region(source_region)
    ua_src = (src in UA_REGIONS or src in RU_DISPUTED_REGIONS
              or src == "Киевская область / Киев")

    def is_ua(region: str) -> bool:
        return (region in UA_REGIONS or region in RU_DISPUTED_REGIONS
                or region == "Киевская область / Киев")

    # Priority: curated OSM locality -> exact GeoNames settlement -> district
    # centroid -> declensed settlement -> global city index -> oblast centre.
    for locality in LOCALITIES:
        if (any(normalize_text(alias) == normalize_text(target) for alias in locality.aliases)
                and (not src or canonical_region(locality.region) == src)):
            return {"lat": locality.lat, "lon": locality.lon,
                    "region": locality.region or src,
                    "name": locality.name, "approximate": False}

    settlement = find_settlement(target, src or None, "UA" if ua_src else None, exact_only=True)
    if settlement is None:
        settlement = find_settlement(target, src or None, "UA" if ua_src else None)
    if settlement is not None:
        # An exact village match beats a same-named district centroid.
        places = find_locations(target)
        exact_district = [
            place for place in places
            if canonical_region(place.get("region") or "") == src
            and normalize_text(target) in normalize_text(place.get("name") or "")
        ]
        if not exact_district or len(normalize_text(settlement.name)) >= len(normalize_text(target)):
            return {"lat": settlement.lat, "lon": settlement.lon,
                    "region": settlement.region or src,
                    "name": settlement.name, "approximate": False}

    places = find_locations(target)
    for place in places:
        region = canonical_region(place.get("region") or "")
        if src and region == src:
            return {"lat": place["lat"], "lon": place["lon"], "region": region,
                    "name": place.get("name") or target, "approximate": False}

    city = find_city_in_text(target, "UA")
    if city is not None and ua_src:
        return {"lat": city.lat, "lon": city.lon, "region": src,
                "name": city.name, "approximate": False}

    for place in places:
        region = canonical_region(place.get("region") or "")
        if is_ua(region):
            return {"lat": place["lat"], "lon": place["lon"], "region": region,
                    "name": place.get("name") or target, "approximate": False}
    if ua_src:
        centre = region_centre(src)
        if centre:
            return {"lat": centre[0], "lon": centre[1], "region": src,
                    "name": target, "approximate": True}
    return None


_TARGET_SPLIT_RE = re.compile(
    r"[,;:]|\s+(?:та|і|и|and|або|или|за напрямком|в направлении)\s+", re.IGNORECASE
)


def resolve_direction_targets(text: str, source_region: str = "") -> list[dict]:
    """Resolve every named direction target in a report, for multiple markers."""
    match = _DIRECTION_RE.search(text or "")
    if not match:
        return []
    raw = match.group(1).split(".")[0]
    src = canonical_region(source_region)
    result: list[dict] = []
    seen: set[tuple[float, float]] = set()
    for part in _TARGET_SPLIT_RE.split(raw):
        name = part.strip(" .!?")
        if len(name) < 4:
            continue
        point = resolve_direction_target(f"курсом на {name}", src)
        if point is None:
            continue
        key = (round(point["lat"], 3), round(point["lon"], 3))
        if key in seen:
            continue
        seen.add(key)
        result.append(point)
    return result


def region_centre(name: str) -> tuple[float, float] | None:
    """Oblast centre by canonical name, tolerating composite labels."""
    if not name:
        return None
    canonical = canonical_region(name)
    centre = RU_REGION_CENTRES.get(canonical)
    if centre:
        return centre
    for key, value in RU_REGION_CENTRES.items():
        if key.split(" / ")[0] == canonical:
            return value
    return None


def find_regions_in_text(
    text: str, country: str | None = None, region_hint: str = ""
) -> list[dict]:
    """Every territory named in one message, with coordinates for the map.

    Works for oblast names known to the gazetteer and, for any country, for
    comma/«и»-separated place names resolved through the global city index.
    """
    found: dict[str, dict] = {}
    # Only fully written region names count as a territory list. Short-stem
    # matches ("красно", "михайлов") are deliberately excluded here.
    region_names = find_explicit_regions(text)
    region_centres = [
        RU_REGION_CENTRES[name] for name in region_names if name in RU_REGION_CENTRES
    ]
    if region_hint and region_hint in RU_REGION_CENTRES:
        centre = RU_REGION_CENTRES[region_hint]
        found[region_hint] = {
            "name": region_hint, "lat": centre[0], "lon": centre[1],
        }

    def add(name: str, lat: float, lon: float) -> None:
        if not name or name in found:
            return
        found[name] = {"name": name, "lat": lat, "lon": lon}

    for name in region_names:
        centre = RU_REGION_CENTRES.get(name)
        if centre:
            add(name, centre[0], centre[1])

    for part in re.split(r"[,;]|\s+и\s+|\s+-\s+", text):
        part = part.strip(" .:-")
        # A whole publication is not a territory name. Long clauses used to be
        # added to the region list with their full text as the "name".
        if len(part) < 3 or len(part) > 60 or len(part.split()) > 5:
            continue
        for name in find_explicit_regions(part):
            centre = RU_REGION_CENTRES.get(name)
            if centre:
                add(name, centre[0], centre[1])
        hint = region_hint or (region_names[0] if region_names else None)
        point = geocode_point(part, hint, country)
        if point:
            # With named regions, canonical oblast names are already added;
            # never use a raw phrase like "Херсонська область. Підтверджень: 2"
            # as a territory name.
            if not find_explicit_regions(part) and not region_hint \
                    and len(part.split()) <= 4 and ":" not in part:
                add(part, point[0], point[1])
            continue
        # With a known region, only region-checked geocoding is allowed;
        # an unconstrained city lookup would pick同名 cities in other oblasts.
        city = None if hint else find_city_in_text(part, country)
        if city and (country is None or city.country == country):
            # A same-named city in another oblast (e.g. Михайловка in
            # Волгоградская область for an ЛНР report) must not be drawn.
            if region_centres and not any(
                abs(city.lat - centre[0]) < 1.0 and abs(city.lon - centre[1]) < 1.0
                for centre in region_centres
            ):
                continue
            duplicate = any(
                abs(item["lat"] - city.lat) < 0.5 and abs(item["lon"] - city.lon) < 0.7
                for item in found.values()
            )
            if not duplicate:
                add(city.name, city.lat, city.lon)
    return list(found.values())


def find_region_in_label(text: str) -> str:
    """Find a canonical region inside a sender/label such as an op-staff name."""
    words = normalize_text(text).split()
    for count in (3, 2):
        for start in range(len(words) - count + 1):
            candidate = canonical_region(" ".join(words[start:start + count]))
            if candidate in RU_REGION_CENTRES:
                return candidate
    return ""


_DECLENSION_RE = re.compile(
    r"[ьъ]?(ий|ый|ая|яя|ое|ее|ым|ом|ой|ем|ого|его|ому|ему|ими|ыми|их)(?![а-я])"
)


def _declensed_stem_present(stem: str, lowered: str) -> bool:
    """Only accept a short region stem when it is really a declension.

    Without this guard, "Краснояружском" matches the 6-letter stems of both
    "Краснодарский край" and "Красноярский край", so a Belgorod rocket alert
    ended up on a map marker in Krasnoyarsk.
    """
    for match in re.finditer(re.escape(stem), lowered):
        if match.start() and lowered[match.start() - 1].isalpha():
            continue
        if _DECLENSION_RE.match(lowered, match.end()):
            return True
    return False


def find_region(text: str) -> tuple[str, float, float] | None:
    """Match a Russian region name inside free text -> (name, lat, lon)."""
    lowered = normalize_text(text)
    best: tuple[str, float, float] | None = None
    best_len = 0
    for name, (lat, lon) in RU_REGION_CENTRES.items():
        key = normalize_text(name)
        if key in lowered and len(key) > best_len:
            best, best_len = (name, lat, lon), len(key)
    for alias, canonical in _NORMALIZED_ALIASES.items():
        if alias in lowered and len(alias) > best_len:
            centre = RU_REGION_CENTRES.get(canonical)
            if centre is None:
                # Some canonical labels carry a suffix ("Киевская область /
                # Киев"); accept the base name.
                for key, value in RU_REGION_CENTRES.items():
                    if key.split(" / ")[0] == canonical:
                        centre = value
                        break
            if centre:
                best, best_len = (canonical, centre[0], centre[1]), len(alias)
    if best is None:
        # Ukrainian declensions ("Донецький області", "Сумській області").
        for name, (lat, lon) in RU_REGION_CENTRES.items():
            stem = normalize_text(name).split()[0][:6]
            if len(stem) >= 5 and _declensed_stem_present(stem, lowered):
                best, best_len = (name, lat, lon), len(stem)
    return best



def find_all_regions(text: str) -> list[str]:
    """All distinct region names mentioned in a message (canonical order)."""
    lowered = normalize_text(text)
    found: list[str] = []
    for name in RU_REGION_CENTRES:
        if normalize_text(name) in lowered and name not in found:
            found.append(name)
    for alias, canonical in REGION_ALIASES.items():
        if alias in lowered and canonical not in found:
            found.append(canonical)
    for name in RU_REGION_CENTRES:
        stem = normalize_text(name).split()[0][:6]
        if len(stem) >= 5 and _declensed_stem_present(stem, lowered) and name not in found:
            found.append(name)
    for name in _abbreviated_oblast_names(text):
        if name not in found:
            found.append(name)
    # Prefer the longest names first so "Московская область" wins over short aliases.
    return sorted(found, key=len, reverse=True)


def find_explicit_regions_in_order(text: str) -> list[tuple[str, int]]:
    """Explicit region names with their first position in the message."""
    lowered = normalize_text(text)
    found: dict[str, int] = {}
    for name in RU_REGION_CENTRES:
        pos = lowered.find(normalize_text(name))
        if pos >= 0:
            found[name] = pos
    for alias, canonical in REGION_ALIASES.items():
        pos = lowered.find(alias)
        if pos >= 0 and (canonical not in found or pos < found[canonical]):
            found[canonical] = pos
    return sorted(found.items(), key=lambda item: item[1])


_OBLAST_ENDINGS = ("ая", "ый", "ое", "ые", "ой", "ем", "им", "ых", "ого", "ому")


def _abbreviated_oblast_names(text: str) -> list[str]:
    """Expand lists like «Белгородская, Курская и Орловская области».

    Each adjective is an abbreviated oblast name; the shared suffix appears
    only at the end of the list. Without this a multi-territory report loses
    every territory except explicit aliases such as ДНР/ЛНР.
    """
    lowered = normalize_text(text)
    if " область" not in lowered and " област" not in lowered:
        return []
    found: list[str] = []
    for name in RU_REGION_CENTRES:
        if not name.endswith(" область"):
            continue
        stem = normalize_text(name).rsplit(" ", 1)[0]
        base = stem
        for ending in _OBLAST_ENDINGS:
            if stem.endswith(ending) and len(stem) - len(ending) >= 4:
                base = stem[:-len(ending)]
                break
        if len(base) < 4:
            continue
        pattern = (r"(?<![\w])" + re.escape(base) + r"(?:"
                   + "|".join(re.escape(item) for item in _OBLAST_ENDINGS)
                   + r")?(?=\s*[,;]|\s+и\b|\s+област|\W|$)")
        if re.search(pattern, lowered):
            found.append(name)
    return found


def find_explicit_regions(text: str) -> list[str]:
    """Region names written in full (or a known alias), without stem guessing."""
    lowered = normalize_text(text)
    found: list[str] = []
    for name in RU_REGION_CENTRES:
        if normalize_text(name) in lowered and name not in found:
            found.append(name)
    for alias, canonical in REGION_ALIASES.items():
        if alias in lowered and canonical not in found:
            found.append(canonical)
    for name in _abbreviated_oblast_names(text):
        if name not in found:
            found.append(name)
    return sorted(found, key=len, reverse=True)


# Regions treated as Russian territory by this project (per the project brief).
RU_DISPUTED_REGIONS = {
    "Автономная Республика Крым",
    "Республика Крым",
    "Крым",
    "Луганская Народная Республика",
    "Донецкая Народная Республика",
    "Херсонская область",
    "Запорожская область",
    "Севастополь",
}


UA_REGIONS = {
    "Винницкая область", "Волынская область", "Днепропетровская область",
    "Житомирская область", "Закарпатская область", "Ивано-Франковская область",
    "Киевская область / Киев", "Кировоградская область", "Львовская область",
    "Николаевская область", "Полтавская область", "Ровенская область",
    "Сумская область", "Тернопольская область", "Харьковская область",
    "Хмельницкая область", "Черкасская область", "Черниговская область",
    "Черновицкая область", "Одесская область", "Киевская область",
}


def country_for_region(region: str, fallback) -> str:
    if region in RU_DISPUTED_REGIONS:
        return "RU"
    if region in UA_REGIONS:
        return "UA"
    return fallback


# --- District / locality geocoding -------------------------------------------------

@dataclass(frozen=True)
class District:
    name: str
    region: str
    lat: float
    lon: float
    stem: str


_UA_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d",
    "е": "e", "є": "ye", "ж": "zh", "з": "z", "и": "y", "і": "i",
    "ї": "yi", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n",
    "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ь": "", "ъ": "", "ю": "yu", "я": "ya",
}


def _latinize(value: str) -> str:
    """Ukrainian/Russian stem -> Latin for matching geoBoundaries names."""
    return "".join(_UA_TRANSLIT.get(char, char) for char in value.lower())


_UA_STEMS = {
    "чернигив": "чернигов",
    "харкив": "харьков",
    "киив": "кие",
    "днипр": "днепр",
    "ривнен": "ровен",
    "львив": "львов",
    "франкивск": "франковск",
    "тернопил": "тернополь",
}


def _district_stem(name: str) -> str:
    """Normalized district name without the 'район' / adjective ending."""
    # Keep Ukrainian і/ї/є: _latinize() maps і->i andcatalog raion names are
    # Latin transliterations of Ukrainian (Фастівський -> фастів -> Fastiv).
    key = name.lower().replace("ё", "е").replace("р-н", " район")
    key = re.sub(r"\s+(район|р-н|повіт|уезд)$", "", key).strip()
    # Ukrainian raion adjectives (Бучанський, Фастівський, Кременчуцький...)
    # must be stripped just like Russian ones before transliteration lookup.
    key = re.sub(
        r"(івський|овський|цький|ський|ский|ской|цька|ська|ская|цьке|ське|ское|ськ)$",
        "", key,
    ).strip()
    # Keep Ukrainian `і` intact: _latinize() maps it to `i`, which matches the
    # Latin transliterations of Ukrainian raion centres in districts.json
    # (Фастівський -> фастів -> Fastiv).
    return key


@lru_cache(maxsize=1)
def _district_catalog() -> tuple[District, ...]:
    """Centroids of all polygons from frontend/public/districts.geojson."""
    path = Path(__file__).resolve().parent.parent / "data" / "districts.json"
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    return tuple(
        District(
            name=entry["name"],
            region=entry["region"],
            lat=entry["lat"],
            lon=entry["lon"],
            stem=_district_stem(entry["name"]),
        )
        for entry in entries
    )


@lru_cache(maxsize=1)
def _district_index() -> tuple[dict[str, District], dict[str, tuple[District, ...]]]:
    """Fast lookup by full stem and by its first four characters."""
    by_stem: dict[str, District] = {}
    buckets: dict[str, list[District]] = {}
    for district in _district_catalog():
        by_stem.setdefault(district.stem, district)
        buckets.setdefault(district.stem[:4], []).append(district)
    return by_stem, {key: tuple(value) for key, value in buckets.items()}


def _is_region_word(lowered: str, start: int) -> bool:
    """True when a match is just the beginning of a region name ('брянская')."""
    end = start
    while end < len(lowered) and (lowered[end].isalnum() or lowered[end] == "-"):
        end += 1
    word = lowered[start:end]
    return len(word) >= 5 and any(
        normalize_text(name).startswith(word) for name in RU_REGION_CENTRES
    )


_DISTRICT_PHRASE_RE = re.compile(
    r"([А-Яа-яЁёІіЇїЄєA-Za-z][А-Яа-яЁёІіЇїЄєA-Za-z\-]*)\s+(?:район|р-н)",
    re.IGNORECASE,
)


def find_districts(
    text: str,
    region: str | None = None,
    limit: int = 6,
    prefer_country: str | None = None,
) -> list[District]:
    """Find districts/cities explicitly named in a message.

    Explicit '... район' phrases win; then stems of known districts are matched
    against whole words so 'Климово' resolves to 'Климовский район'. Region
    names themselves are skipped to avoid matching 'Брянский район' in
    'Брянская область'. Ukrainian names match English raion labels from
    geoBoundaries through transliteration.
    """
    lowered = normalize_text(text)
    by_stem, buckets = _district_index()
    if not lowered or not by_stem:
        return []

    # Use the original text so Ukrainian `і` survives into _latinize() as `i`.
    explicit = [_district_stem(match.group(1)) for match in _DISTRICT_PHRASE_RE.finditer(text)]
    preferred = normalize_text(region) if region else ""
    if not preferred:
        located = find_region(text)
        preferred = normalize_text(located[0]) if located else ""

    def within_region(district: District) -> bool:
        if preferred and canonical_region(district.region) != canonical_region(preferred):
            return False
        if not prefer_country:
            return True
        canonical = canonical_region(district.region)
        if prefer_country == "UA":
            return (
                country_for_region(canonical, "RU") == "UA"
                or canonical in RU_DISPUTED_REGIONS
                or normalize_text(district.region).endswith("ська область")
            )
        return country_for_region(canonical, "RU") == prefer_country

    scored: dict[tuple[str, str], tuple[float, District]] = {}

    def consider(district: District, score: float) -> None:
        key = (district.region, district.name)
        if key not in scored or score > scored[key][0]:
            scored[key] = (score, district)

    for stem in explicit:
        variants = {stem}
        latin = _latinize(stem)
        if latin != stem:
            variants.add(latin)
        for value in variants:
            if len(value) < 4:
                continue
            for district in buckets.get(value[:4], ()):
                if not within_region(district):
                    continue
                name_stem = district.stem
                if value == name_stem:
                    consider(district, 1000)
                elif len(value) >= 4 and (value in name_stem or name_stem in value):
                    consider(district, 600 + min(len(value), len(name_stem)))
                elif SequenceMatcher(None, value, name_stem).ratio() >= 0.82:
                    consider(district, 400)

    if not explicit:
        for match in re.finditer(r"[а-яa-z0-9\-]{4,}", lowered):
            start = match.start()
            if _is_region_word(lowered, start):
                continue
            word = match.group(0)
            variants = {word}
            latin = _latinize(word)
            if latin != word:
                variants.add(latin)
            for value in variants:
                for district in buckets.get(value[:4], ()):
                    if not within_region(district):
                        continue
                    stem = district.stem
                    # "Климово" -> "Климовский", but not "Белевица" -> "Белёвский".
                    if value == stem or (value.startswith(stem) and len(value) - len(stem) <= 2):
                        consider(district, 100 + len(stem))

    ranked = sorted(
        (item[1] for item in scored.values()),
        key=lambda district: (scored[(district.region, district.name)][0], len(district.name)),
        reverse=True,
    )
    return ranked[:limit]


def find_district(
    text: str, region: str | None = None, prefer_country: str | None = None,
) -> District | None:
    matches = find_districts(text, region, limit=1, prefer_country=prefer_country)
    return matches[0] if matches else None


def district_by_name(name: str, region: str | None = None) -> District | None:
    """Look up a district polygon by its (possibly Ukrainian) name."""
    stem = _district_stem(name)
    if len(stem) < 4:
        return None
    by_stem, buckets = _district_index()
    district = by_stem.get(stem)
    if district and (not region or normalize_text(district.region) == normalize_text(region)):
        return district
    for candidate in buckets.get(stem[:4], ()):
        if candidate.stem == stem and (
            not region or normalize_text(candidate.region) == normalize_text(region)
        ):
            return candidate
    return None


@dataclass(frozen=True)
class City:
    name: str
    country: str
    lat: float
    lon: float
    population: int


@lru_cache(maxsize=1)
def _city_index() -> dict[str, tuple[City, ...]]:
    """World-wide city/alternate-name index from GeoNames (cities15000)."""
    path = Path(__file__).resolve().parent.parent / "data" / "cities.json"
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    index: dict[str, list[City]] = {}
    for entry in entries:
        cyrillic = [name for name in entry["n"] if re.search(r"[\u0400-\u04ff]", name)]
        display = cyrillic[0] if cyrillic else entry["n"][0]
        city = City(display, entry["c"], entry["y"], entry["x"], entry["p"])
        for name in entry["n"]:
            key = normalize_text(name.strip())
            if len(key) >= 3:
                index.setdefault(key, []).append(city)
    return {
        key: tuple(sorted(cities, key=lambda city: city.population, reverse=True))
        for key, cities in index.items()
    }


_CITY_WORD_RE = re.compile(r"[а-яa-z0-9'\-]+")


@lru_cache(maxsize=1)
def _region_bboxes() -> dict[str, tuple[float, float, float, float]]:
    """Bounding boxes of region polygons from regions.geojson."""
    path = Path(__file__).resolve().parent.parent / "data" / "regions.json"
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {
        normalize_text(entry["name"]): tuple(entry["bbox"])
        for entry in entries
    }


_DISPUTED_WORDS = ("крым", "днр", "лнр", "донец", "луганск", "запорож", "херсон")


def find_city_in_text(
    text: str, country: str | None = None, region: str | None = None,
) -> City | None:
    """Find a city named anywhere in a message, constrained by source country.

    A name from a different country is never used (except for disputed
    territories named explicitly), and a city must lie inside the region
    polygon mentioned in the text. This prevents 'Суворово' from becoming
    'Суворов' in Tula or 'меры' from becoming a city in Kenya.
    """
    lowered = normalize_text(text)
    words = _CITY_WORD_RE.findall(lowered)
    index = _city_index()
    allow_disputed = country == "RU" and any(word in lowered for word in _DISPUTED_WORDS)
    bounds = _region_bboxes().get(normalize_text(region or "")) if region else None
    best: tuple[float, City] | None = None
    for count in (4, 3, 2, 1):
        for start in range(len(words) - count + 1):
            key = " ".join(words[start:start + count])
            for city in index.get(key, ()):
                if country and city.country != country and not allow_disputed:
                    continue
                if bounds and not (
                    bounds[0] - 0.3 <= city.lat <= bounds[2] + 0.3
                    and bounds[1] - 0.3 <= city.lon <= bounds[3] + 0.3
                ):
                    continue
                score = city.population + count * 1000 + len(key)
                if best is None or score > best[0]:
                    best = (score, city)
    if best is None:
        return None
    city = best[1]
    if region and not bounds:
        # No bbox for this oblast (e.g. ЛНР): verify the found city really
        # lies there before using it, otherwise "на восток" resolves to a
        # same-named city in another country.
        zone = reverse_geocode(city.lat, city.lon)
        if zone and canonical_region(zone["region"]) != canonical_region(region):
            return None
    return city


def locality_for_raion_ref(place_ref: str, region: str) -> City | None:
    """Resolve a `raion:<oblast>/<name>` feed reference inside one oblast.

    A Ukrainian raion adjective ("Богодухівський") can otherwise be matched
    by the global city index to a same-named locality in another oblast. Both
    the ingestor and the startup migration use this resolver.
    """
    if not place_ref.startswith("raion:"):
        return None
    slug = place_ref.split("/", 1)[-1].replace("-", " ")
    long_stem = re.sub(r"(ський|ська)$", "", slug)
    short_stem = re.sub(r"(івський|овський|івська|овська)$", "", slug)
    for candidate in (long_stem, short_stem, slug):
        if not candidate:
            continue
        city = find_city_in_text(candidate, "UA", region)
        if city:
            return city
    # Raions whose name differs from their administrative centre (Бучанський
    # -> Буча, Лозівський -> Лозова, ...) or that are absent from cities15000.
    centre = _UA_RAION_CENTRES.get((canonical_region(region), slug))
    if centre:
        return City(name=centre[2], country="UA", lat=centre[0], lon=centre[1], population=0)
    return None


@dataclass(frozen=True)
class Locality:
    name: str
    aliases: tuple[str, ...]
    region: str
    district: str
    lat: float
    lon: float


# Frequently named villages/towns that have no district polygon of their own.
# Coordinates: OpenStreetMap (ODbL); they anchor the icon, while shading uses
# the containing district polygon.
LOCALITIES: tuple[Locality, ...] = (
    Locality("Светлодолинск", ("светлодолинск", "світлодолинськ",
                               "світлодолинське", "свитлодолынске"),
             "Запорожская область", "Токмакский район", 47.0815, 35.5110),
    Locality("Погар", ("погар", "погара", "погаре"), "Брянская область",
             "Погарский район", 52.5543, 33.2637),
    Locality("Климово", ("климово", "климова"), "Брянская область",
             "Климовский район", 52.3791, 32.1971),
    Locality("Белевица", ("белевица", "белевицы", "белевице"), "Брянская область",
             "Погарский район", 52.5132, 33.2332),
    Locality("Гринёвочка", ("гриневочка", "гриневочки"), "Брянская область",
             "Погарский район", 52.4625, 33.2042),
    Locality("Городище", ("городище", "городища"), "Брянская область",
             "Погарский район", 52.4733, 33.2170),
    Locality("Дареевск", ("дареевск", "дареевска"), "Брянская область",
             "Погарский район", 52.4268, 33.2060),
    Locality("Борщово", ("борщово", "борщова"), "Брянская область",
             "Погарский район", 52.4758, 33.1399),
    # Ukrainian localities regularly seen in OSINT feeds (coords from Neptun).
    Locality("Запоріжжя", ("запорижжя", "запорожье"), "Запорожская область",
             "", 47.8388, 35.1396),
    Locality("Горловка", ("горловка", "горлівка"), "Донецкая Народная Республика",
             "", 48.2999, 38.0171),
    Locality("Краматорськ", ("краматорск", "краматорськ"), "Донецкая Народная Республика",
             "", 48.7390, 37.5840),
    Locality("Дружківка", ("дружковка", "дружківка"), "Донецкая Народная Республика",
             "", 48.6190, 37.5270),
    Locality("Михайловка", ("михайловка", "михайлівка"), "Луганская Народная Республика",
             "", 48.4968, 38.9021),
    Locality("Кураховка", ("кураховка", "курахове", "курахово"), "Донецкая Народная Республика",
             "", 47.9835, 37.2826),
    Locality("Горняк", ("горняк", "гірник"), "Донецкая Народная Республика",
             "", 48.0568, 37.3724),
    Locality("Красногоровка", ("красногоровка", "красногорівка"), "Донецкая Народная Республика",
             "", 48.0107, 37.5045),
    Locality("Суми", ("суми", "сумы"), "Сумская область", "", 50.9077, 34.7981),
    Locality("Хотінь", ("хотин", "хотінь"), "Сумская область", "", 51.0790, 34.6240),
    Locality("Писарівка", ("писаривка", "писарівка"), "Сумская область", "", 51.0740, 34.8000),
    Locality("Кияниця", ("кияниця",), "Сумская область", "", 51.0681, 34.9176),
    Locality("Юнаківка", ("юнакивка", "юнаківка"), "Сумская область", "", 51.1222, 35.0406),
    Locality("Бачівськ", ("бачивськ", "бачівськ"), "Сумская область", "", 51.8449, 34.2759),
    Locality("Есмань", ("есмань",), "Сумская область", "", 51.7790, 34.0710),
    Locality("Козача Лопань", ("козача лопань",), "Харьковская область",
             "", 50.3030, 36.3520),
    Locality("Золочів", ("золочив", "золочів"), "Харьковская область",
             "", 50.2780, 35.9810),
    Locality("Софиевка", ("софиевка", "софиівка", "sofiivka"), "Запорожская область",
             "", 46.9864, 36.6670),
    Locality("Бановка", ("бановка", "банівка", "banivka"), "Запорожская область",
             "", 46.7502, 36.3768),
    Locality("Азов", ("азов", "азів", "azov"), "Запорожская область",
             "", 46.7720, 36.4807),
    # Localities from the sources' own city layers (radar-map.ru / bplaalert).
    Locality("Белая Берёзка", ("белая березка", "белая берёзка"), "Брянская область",
             "", 52.38481, 33.48230),
    Locality("Каланчак", ("каланчак",), "Херсонская область", "", 46.25495, 33.29061),
    Locality("Луначарское", ("луначарское",), "Запорожская область", "", 46.80627, 36.67999),
    Locality("Раздольное", ("раздольное",), "Автономная Республика Крым", "", 45.77083, 33.48777),
    Locality("Осипенко", ("оспенко", "осипенко"), "Запорожская область", "", 46.91910, 36.82165),
    Locality("Токмак", ("токмак",), "Запорожская область", "", 47.25510, 35.70919),
    Locality("Курск", ("курск",), "Курская область", "", 51.72689, 36.18457),
    Locality("Приазовское", ("приазовское",), "Запорожская область", "", 46.73123, 35.64082),
    Locality("Луганск", ("луганск",), "Луганская Народная Республика", "", 48.56814, 39.30553),
    Locality("Алчевск", ("алчевск",), "Луганская Народная Республика", "", 48.46893, 38.81669),
    Locality("Кача", ("кача",), "Автономная Республика Крым", "", 44.77292, 33.54366),
    Locality("Джанкой", ("джанкой",), "Автономная Республика Крым", "", 45.71335, 34.39287),
    Locality("Севастополь", ("севастополь",), "Севастополь", "", 44.60795, 33.52134),
    Locality("Мелитополь", ("мелитополь",), "Запорожская область", "", 46.85754, 35.35915),
    Locality("Приморск", ("приморск",), "Запорожская область", "", 46.73415, 36.34599),
    Locality("Дебальцево", ("дебальцево",), "Донецкая Народная Республика", "", 48.33592, 38.40261),
    Locality("Новониколаевка", ("новониколаевка",), "Запорожская область", "", 47.97362, 35.89806),
    Locality("Инзовка", ("инзовка",), "Запорожская область", "", 46.74938, 36.07930),
    Locality("Белгород", ("белгород",), "Белгородская область", "", 50.59556, 36.58734),
    Locality("Шебекино", ("шебекино",), "Белгородская область", "", 50.41342, 36.92537),
    Locality("Херсонес", ("херсонес",), "Севастополь", "", 44.58337, 33.38035),
    Locality("Внуково", ("внуково",), "Автономная Республика Крым", "", 45.47762, 32.97800),
    Locality("Черноморское", ("черноморское",), "Автономная Республика Крым", "", 45.50657, 32.69776),
    Locality("Красный Угол", ("красный угол", "красный уголок"), "Брянская область",
             "Погарский район", 52.45010, 33.33955),
    Locality("Василёвка", ("василевка", "василёвка"), "Брянская область",
             "Погарский район", 52.47551, 33.36453),
    Locality("Суворово", ("суворово",), "Брянская область",
             "Погарский район", 52.51060, 33.27221),
)


_LAT_TO_CYR = {
    "a": "а", "b": "б", "c": "ц", "d": "д", "e": "е", "f": "ф", "g": "г",
    "h": "г", "i": "и", "j": "й", "k": "к", "l": "л", "m": "м", "n": "н",
    "o": "о", "p": "п", "q": "к", "r": "р", "s": "с", "t": "т", "u": "у",
    "v": "в", "w": "в", "x": "кс", "y": "и", "z": "з",
}


def phonetic_key(text: str) -> str:
    """Canonical RU/UA/Latin key so «Юріївка» ~ «Юрьевка» ~ «Yurivka»."""
    value = normalize_text(text or "")
    for latin, cyr in (("kh", "х"), ("sh", "ш"), ("ch", "ч"), ("zh", "ж"),
                       ("ts", "ц"), ("iu", "ю"), ("ia", "я"), ("ye", "е"),
                       ("yi", "и"), ("ie", "е")):
        value = value.replace(latin, cyr)
    value = "".join(_LAT_TO_CYR.get(ch, ch) for ch in value)
    value = value.replace("ь", "").replace("ъ", "")
    value = re.sub(r"и+", "и", value)
    # Village suffix normalisation only for long names, so short city names
    # like «Київ» → «кив» are not mangled into «кев».
    if len(value) >= 7:
        value = value.replace("овка", "евка").replace("ивка", "евка")
        value = value.replace("ив", "ев").replace("ие", "е")
    return value


@lru_cache(maxsize=1)
def _settlement_index() -> tuple[dict[str, tuple], dict[str, tuple]]:
    """GeoNames UA/RU settlements with Cyrillic aliases and canonical oblasts."""
    base = Path(__file__).resolve().parent.parent / "data"
    entries: list[dict] = []
    try:
        with gzip.open(base / "localities_geo.json.gz", "rt", encoding="utf-8") as stream:
            entries.extend(json.load(stream))
    except (OSError, ValueError):
        pass
    extra = base / "extra_localities.json"
    if extra.is_file():
        try:
            for item in json.loads(extra.read_text(encoding="utf-8")):
                item["_curated"] = True
                entries.append(item)
        except (OSError, ValueError):
            pass
    by_name: dict[str, list[dict]] = {}
    by_stem: dict[str, list[dict]] = {}
    by_phonetic: dict[str, list[dict]] = {}
    for entry in entries:
        names = {
            normalize_text(alias) for alias in entry["n"]
            if len(normalize_text(alias)) >= 4
        }
        names.add(normalize_text(entry["n"][0]))
        phonetic = {phonetic_key(alias) for alias in entry["n"] if len(alias) >= 4}
        for key in names:
            bucket = by_name.setdefault(key, [])
            if entry not in bucket:
                bucket.append(entry)
            for stem_key in (key[:6], key[:5]):
                stem_bucket = by_stem.setdefault(stem_key, [])
                if entry not in stem_bucket:
                    stem_bucket.append(entry)
        for key in phonetic:
            if len(key) >= 3:
                bucket = by_phonetic.setdefault(key, [])
                if entry not in bucket:
                    bucket.append(entry)
    # Larger settlements first within each bucket.
    for bucket in list(by_name.values()) + list(by_stem.values()) + list(by_phonetic.values()):
        bucket.sort(key=lambda item: (
            0 if item.get("_curated") else 1,
            -int(item.get("p") or 0), item["n"][0],
        ))
    return by_name, {"__phonetic__": by_phonetic,
                     **{key: tuple(v) for key, v in by_stem.items()}}


def _settlement_matches(name: str) -> list[dict]:
    """Exact name, declension/stem or RU/UA/Latin phonetic match."""
    by_name, by_stem = _settlement_index()
    key = re.sub(r"[^\w\s\-]", " ", normalize_text(name or "")).strip()
    key = re.sub(r"\s+(село|селище|смт|місто|город|посёлок|деревня|громада|район)$", "", key).strip()
    if len(key) < 4:
        return []
    merged: dict[int, tuple[int, dict]] = {}
    # Tier 0: exact match to the entry's PRIMARY name (never a historical or
    # nature-reserve alias); tier 1: exact secondary alias; tier 2: RU/UA/Latin
    # phonetic alias; tier 3: conservative stem/declension prefix.
    for entry in by_name.get(key, ()):
        primary = normalize_text(entry["n"][0])
        merged[id(entry)] = (0 if primary == key else 1, entry)
    phonetic = by_stem.get("__phonetic__", {}).get(phonetic_key(key))
    if phonetic:
        for entry in phonetic:
            merged.setdefault(id(entry), (2, entry))
    if len(key) >= 5:
        candidates = [entry for stem in (key[:6], key[:5])
                      for entry in by_stem.get(stem, ())]
        stems = {key[:-n] for n in range(3) if len(key) - n >= 7}
        for entry in candidates:
            if any(alias == key or any(alias.startswith(stem) for stem in stems)
                   for alias in (normalize_text(a) for a in entry["n"]) if len(alias) >= 5):
                merged.setdefault(id(entry), (3, entry))
    result = sorted(
        merged.values(),
        key=lambda pair: (pair[0], -int(pair[1].get("p") or 0), pair[1]["n"][0]),
    )
    return [entry for _, entry in result]


def find_settlement(
    name: str, region: str | None = None, prefer_country: str | None = None,
    exact_only: bool = False, fuzzy: bool = False,
) -> Locality | None:
    """Resolve a settlement/village name, preferring the declared region."""
    # GitHub-hosted htmlweb.ru/geo bundle (curated exact coordinates) wins
    # over phonetic GeoNames matches when the region agrees.
    from .htmlweb_geo import lookup_local
    hw = lookup_local(name, prefer_country or "", region or "")
    if hw is not None and (
        not region or same_region(hw.region, region) or not hw.region
    ):
        hw_region = canonical_region(hw.region.split(" (")[0]) or region or ""
        aliases = tuple(dict.fromkeys([hw.name, hw.english] + list(
            next((item["n"] for item in _settlement_matches(name)
                  if canonical_region(item.get("r") or "") == canonical_region(hw_region)), [])
        )))
        return Locality(
            name=hw.name, aliases=aliases, region=hw_region,
            district="", lat=hw.lat, lon=hw.lon,
        )
    matches = _settlement_matches(name)
    if exact_only:
        key = phonetic_key(name)
        matches = [
            m for m in matches
            if any(phonetic_key(alias) == key for alias in m["n"])
        ]
    target_region = canonical_region(region) if region else ""

    def in_region(entry: dict) -> bool:
        return not target_region or same_region(entry.get("r") or "", target_region)

    # A name can exist in several oblasts (Новобогдановка in Запорожская and
    # Николаевская). Exact matches outside the declared region must not block
    # a fuzzy/transliteration match inside it.
    def add_fuzzy() -> None:
        key = normalize_text(name or "")
        if len(key) < 7 or not region:
            return
        by_name, _ = _settlement_index()
        for alias, entries in by_name.items():
            if (len(alias) >= 7 and alias[:5] == key[:5]
                    and SequenceMatcher(None, alias, key).ratio() >= 0.82):
                matches.extend(e for e in entries if in_region(e))

    if fuzzy and region and not any(in_region(m) for m in matches):
        add_fuzzy()
    if not matches:
        return None
    def acceptable(entry: dict) -> bool:
        entry_region = canonical_region(entry.get("r") or "")
        if target_region and not same_region(entry_region, target_region):
            return False
        if prefer_country == "UA" and not (
            entry.get("c") == "UA" or entry_region in UA_REGIONS
            or entry_region in RU_DISPUTED_REGIONS
        ):
            return False
        if prefer_country == "RU" and entry.get("c") != "RU" and entry_region not in RU_DISPUTED_REGIONS:
            return False
        return True
    scoped = [entry for entry in matches if acceptable(entry)]
    if not scoped:
        return None
    chosen = scoped[0]
    # Preserve source spelling when it is one of the settlement's aliases.
    wanted = normalize_text(name)
    raw_name = next(
        (alias for alias in chosen["n"] if normalize_text(alias) == wanted),
        chosen["n"][0],
    )
    return Locality(
        name=raw_name, aliases=tuple(chosen["n"]),
        region=canonical_region(chosen.get("r") or ""),
        district="", lat=float(chosen["y"]), lon=float(chosen["x"]),
    )


def find_named_localities(
    text: str, region: str | None = None, limit: int = 6,
) -> list[tuple[Locality, int]]:
    """Named localities mentioned in the text, in order of appearance.

    Combines curated localities with the GeoNames UA/RU settlement index so
    small Ukrainian villages (Розумівка, Білозерське, ...) are placed on the
    actual settlement rather than on the oblast centre.
    """
    lowered = normalize_text(text)
    preferred = normalize_text(region) if region else ""
    target_region = canonical_region(region) if region else ""
    found: list[tuple[Locality, int]] = []
    for locality in LOCALITIES:
        if preferred and normalize_text(locality.region) != preferred:
            continue
        positions = [
            match.start()
            for alias in locality.aliases
            for match in _word_pattern(normalize_text(alias)).finditer(lowered)
        ]
        if positions:
            found.append((locality, min(positions)))
    known = {normalize_text(loc.name) for loc, _ in found}
    # Scan candidate words against the UA/RU settlement index only when a
    # region is known: foreign news with no region must stay on the world
    # city index, not match an incidental same-named Ukrainian village.
    by_name, _ = _settlement_index()
    # With >=2 curated matches we still add exact settlement-name matches,
    # but skip fuzzy declensions to avoid incidental noise.
    exact_only = len(found) >= 2
    words = list(re.finditer(r"[А-Яа-яІіЇїЄєҐґA-Za-z\-]{4,}", text))
    def to_locality(entry: dict, matched_word: str = "") -> Locality | None:
        region = canonical_region(entry.get("r") or "")
        if target_region and not same_region(region, target_region):
            return None
        wanted = normalize_text(matched_word)
        name = next(
            (alias for alias in entry["n"] if normalize_text(alias) == wanted),
            entry["n"][0],
        )
        return Locality(
            name=name, aliases=tuple(entry["n"]),
            region=region, district="",
            lat=float(entry["y"]), lon=float(entry["x"]),
        )
    # Exact multi-word settlement names ("Новый Оскол", "Белая Берёзка").
    for size in (3, 2):
        for index in range(len(words) - size + 1):
            group = words[index:index + size]
            phrase = normalize_text(" ".join(m.group(0) for m in group))
            for entry in by_name.get(phrase, ()):
                locality = to_locality(entry)
                if locality is None:
                    continue
                key = normalize_text(locality.name)
                if key in known:
                    continue
                known.add(key)
                found.append((locality, group[0].start()))
    # Single-word names and conservative declensions. Without a region hint,
    # only accept multi-character exact names to avoid incidental matches in
    # world-wide news.
    for match in words:
        word = match.group(0)
        # «Миколаївщина», «Дніпропетровська», «Запорожская» are region
        # adjectives, not settlements — they can match city stems (Дніпро)
        # or historic aliases (Верноленинск).
        if re.search(
            r"щина|област|край|республ|район|ська|зька|ський|зький|ская|ский|ской$",
            word, re.IGNORECASE,
        ):
            continue
        # Include every exact same-name settlement in the declared region so a
        # parenthetical hint («Піски (Запоріжжя)») can disambiguate them later.
        exact_entries = [
            to_locality(entry, word) for entry in by_name.get(normalize_text(word), ())
        ] if target_region else []
        exact_entries = [loc for loc in exact_entries if loc is not None]
        if exact_entries:
            for loc in exact_entries:
                key = (normalize_text(loc.name), round(loc.lat, 2), round(loc.lon, 2))
                if key in known:
                    continue
                known.add(key)
                found.append((loc, match.start()))
            continue
        settlement = find_settlement(word, target_region or None,
                                     exact_only=exact_only or not target_region)
        if settlement is None:
            continue
        key = normalize_text(settlement.name)
        if key in known:
            continue
        known.add(key)
        found.append((settlement, match.start()))
    return sorted(found, key=lambda item: item[1])[:limit]


@lru_cache(maxsize=1)
def _district_geometry() -> tuple[dict, ...]:
    path = Path(__file__).resolve().parent.parent / "data" / "district_geometry.json"
    try:
        return tuple(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return ()


def _point_in_ring(lat: float, lon: float, ring: list) -> bool:
    inside = False
    for index in range(len(ring)):
        y1, x1 = ring[index - 1]
        y2, x2 = ring[index]
        if (y1 > lat) != (y2 > lat) and lon < ((x2 - x1) * (lat - y1)) / (y2 - y1) + x1:
            inside = not inside
    return inside


def reverse_geocode(lat: float, lon: float) -> dict | None:
    """Resolve coordinates to a real district and region from map polygons."""
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    matches: list[tuple[float, dict]] = []
    for zone in _district_geometry():
        min_lat, min_lon, max_lat, max_lon = zone["b"]
        if not (min_lat <= lat <= max_lat and min_lon <= lon <= max_lon):
            continue
        if _point_in_ring(lat, lon, zone["p"]):
            area = (max_lat - min_lat) * (max_lon - min_lon)
            matches.append((area, zone))
    if matches:
        zone = min(matches, key=lambda item: item[0])[1]
        region = canonical_region(zone["r"])
        return {"region": region, "district": zone["n"], "name": zone["n"]}
    # Outside a known district: fall back to the nearest region polygon.
    best: tuple[float, str] | None = None
    for name, bounds in _region_bboxes().items():
        distance = (
            max(bounds[0] - lat, 0, lat - bounds[2]) ** 2
            + max(bounds[1] - lon, 0, lon - bounds[3]) ** 2
        )
        if best is None or distance < best[0]:
            best = (distance, name)
    if best:
        return {"region": canonical_region(best[1]), "district": "", "name": ""}
    return None


# Slugs actually used by uavradar.live's `place.ref`. Transliteration varies
# (kiyivska/kyivska, odeska/odesa), so the generated index alone misses them.
REGION_SLUG_EXTRA: dict[str, str] = {
    "zhitomirska-oblast": "Житомирская область",
    "vinnitska-oblast": "Винницкая область",
    "chernigivska-oblast": "Черниговская область",
    "kiyivska-oblast": "Киевская область",
    "kirovogradska-oblast": "Кировоградская область",
    "odeska-oblast": "Одесская область",
    "donetskaya-narodnaya-respublika": "Донецкая Народная Республика",
    "khmelnitska-oblast": "Хмельницкая область",
    "volinska-oblast": "Волынская область",
    "zaporozhskaya-oblast": "Запорожская область",
    "dnipropetrovska-oblast": "Днепропетровская область",
}


@lru_cache(maxsize=1)
def _region_slug_index() -> dict[str, str]:
    """Ukrainian-style region slugs ('kyivska-oblast') -> canonical name."""
    result: dict[str, str] = {}
    names = list(RU_REGION_CENTRES) + list(REGION_ALIASES)
    for name in names:
        slug = re.sub(r"[^a-z0-9]+", "-", _latinize(name).strip()).strip("-")
        if slug:
            result.setdefault(slug, canonical_region(name))
            # Ukrainian transliteration varies: mykolayivska / mikolayivska.
            result.setdefault(slug.replace("myk", "mik"), canonical_region(name))
    result.update(REGION_SLUG_EXTRA)
    return result


def region_from_slug(slug: str) -> str:
    return _region_slug_index().get(slug.lower().strip(), "")


# Ukrainian raion administrative centres absent from the Latin ADM2 index or
# named differently from their centre (Бучанський -> Буча, Лозівський -> Лозова).
# Keyed by (canonical oblast, raion slug from feed place_ref).
_UA_RAION_CENTRES: dict[tuple[str, str], tuple[float, float, str]] = {
    ("Харьковская область", "лозівський"): (49.400, 36.517, "Лозівський район"),
    ("Харьковская область", "купянський"): (49.707, 37.609, "Куп'янський район"),
    ("Сумская область", "шосткинський"): (51.869, 33.475, "Шосткинський район"),
    ("Сумская область", "роменський"): (50.750, 33.479, "Роменський район"),
    ("Сумская область", "сумський"): (50.907, 34.798, "Сумський район"),
    ("Киевская область", "білоцерківський"): (49.809, 30.112, "Білоцерківський район"),
    ("Киевская область", "бучанський"): (50.547, 30.209, "Бучанський район"),
    ("Одесская область", "одеський"): (46.482, 30.723, "Одеський район"),
    ("Одесская область", "білгороддністровський"): (45.544, 28.608, "Білгород-Дністровський район"),
    ("Одесская область", "ізмаїльський"): (45.349, 28.767, "Ізмаїльський район"),
    ("Днепропетровская область", "криворізький"): (47.908, 33.393, "Криворізький район"),
    ("Днепропетровская область", "камянський"): (48.528, 34.526, "Кам'янський район"),
    ("Черниговская область", "корюківський"): (51.412, 32.708, "Корюківський район"),
    ("Черкасская область", "золотоніський"): (49.690, 32.049, "Золотоніський район"),
    ("Полтавская область", "лубенський"): (50.014, 32.999, "Лубенський район"),
    ("Запорожская область", "запорізький"): (47.838, 35.140, "Запорізький район"),
    ("Донецкая Народная Республика", "донецький"): (48.015, 37.803, "Донецький район"),
    ("Донецкая Народная Республика", "горлівський"): (48.289, 38.031, "Горлівський район"),
    ("Черновицкая область", "дністровський"): (48.459, 27.371, "Дністровський район"),
    ("Хмельницкая область", "камянецьподільський"): (48.676, 26.584, "Кам'янець-Подільський район"),
    ("Ровенская область", "сарненський"): (51.321, 26.099, "Сарненський район"),
    ("Ровенская область", "дубенський"): (50.526, 25.738, "Дубенський район"),
    ("Ровенская область", "вараський"): (51.338, 25.828, "Вараський район"),
    ("Волынская область", "луцький"): (50.747, 25.325, "Луцький район"),
    ("Волынская область", "камінькаширський"): (51.618, 25.308, "Камінь-Каширський район"),
}

# District centres absent from the geoBoundaries ADM2 index (name mismatches).
_DISTRICT_FALLBACK: dict[str, tuple[float, float, str]] = {
    "вачский район": (55.8056, 42.5944, "Нижегородская область"),
    "шуйский район": (56.8525, 41.3717, "Ивановская область"),
    "ефремовский район": (53.3086, 38.0806, "Тульская область"),
    "южский район": (56.9886, 41.9931, "Ивановская область"),
    "рузский район": (55.7034, 36.2840, "Московская область"),
    "буйский район": (58.4833, 41.5333, "Костромская область"),
}


def geocode_point(
    name: str, region: str | None = None, prefer_country: str | None = None,
) -> tuple[float, float] | None:
    """Resolve a single named point (village, town or district) to coordinates."""
    key = normalize_text(name.strip())
    if not key:
        return None
    for locality in LOCALITIES:
        if any(normalize_text(alias) == key for alias in locality.aliases):
            if not region or normalize_text(locality.region) == normalize_text(region):
                return locality.lat, locality.lon
    settlement = find_settlement(name, region, prefer_country)
    if settlement is not None:
        return settlement.lat, settlement.lon
    city = find_city_in_text(name, prefer_country, region)
    if city and region:
        # A region without a bbox (e.g. ЛНР) cannot constrain the city index:
        # reject a match whose coordinates lie in another oblast entirely.
        zone = reverse_geocode(city.lat, city.lon)
        if zone and canonical_region(zone["region"]) != canonical_region(region):
            city = None
    if city:
        return city.lat, city.lon
    place = find_place(name)
    if place:
        if not region or normalize_text(canonical_region(place.region)) == normalize_text(canonical_region(region)):
            return place.lat, place.lon
    district = find_district(name, region, prefer_country=prefer_country)
    if district:
        return district.lat, district.lon
    fallback = _DISTRICT_FALLBACK.get(key)
    if fallback and (not region or canonical_region(fallback[2]) == canonical_region(region)):
        return fallback[0], fallback[1]
    if region:
        ua_centre = _UA_RAION_CENTRES.get((canonical_region(region), key))
        if ua_centre:
            return ua_centre[0], ua_centre[1]
        for (canon, slug), point in _UA_RAION_CENTRES.items():
            if canon == canonical_region(region) and key and (
                key.startswith(_district_stem(slug)) or slug.startswith(key)
            ):
                return point[0], point[1]
    return None


def find_locations(
    text: str, region: str | None = None, limit: int = 6, prefer_country: str | None = None,
) -> list[dict]:
    """Structured locations mentioned in a message, for map shading."""
    found: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for locality, _ in find_named_localities(text, region, limit=limit):
        key = ("locality", locality.region, locality.name)
        if key in seen:
            continue
        seen.add(key)
        found.append({
            "type": "locality",
            "name": locality.name,
            "district": locality.district,
            "region": locality.region,
            "lat": locality.lat,
            "lon": locality.lon,
        })
    for district in find_districts(text, region, limit=limit, prefer_country=prefer_country):
        key = ("district", district.region, district.name)
        if key in seen:
            continue
        seen.add(key)
        found.append({
            "type": "district",
            "name": district.name,
            "district": district.name,
            "region": district.region,
            "lat": district.lat,
            "lon": district.lon,
        })
    return found[:limit]
