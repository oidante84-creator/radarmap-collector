"""Rule-based extraction of threat events from Russian/Ukrainian OSINT messages."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone

from ..schemas import Country, EventSubtype, EventType, RawEvent
from .chains import match_chain
from .gazetteer import (
    RU_REGION_CENTRES,
    canonical_region,
    country_for_region,
    find_city_in_text,
    find_explicit_regions,
    find_explicit_regions_in_order,
    find_district,
    find_locations,
    geocode_point,
    find_named_localities,
    find_place,
    find_region,
    normalize_text,
)

PATTERNS: list[tuple[EventType, EventSubtype, tuple[str, ...], float]] = [
    (EventType.OTHER, EventSubtype.AIRPORT_CLOSED,
     ("аэропорт закрыт", "закрытие аэропорта", "аэропорт.*закрыт"), 0.85),
    (EventType.OTHER, EventSubtype.BRIDGE_CLOSED,
     ("крымск.*мост.*закры", "закрытие крымского моста",
      "мост.*перекрыт", "перекрытие движения", "перекрыт.*мост",
      "закрыт.*мост", "перекрытие.*мост"), 0.85),
    (EventType.STRIKE, EventSubtype.ARTILLERY,
     ("артобстрел", "артиллери", "артилерій", "обстріл", "artillery", "обстрел"), 0.8),
    # Live explosion/strike reports from any country (e.g. «💥 Вознесенськ/р-н - вибухи»).
    (EventType.STRIKE, EventSubtype.UNKNOWN,
     ("💥", "вибух", "взрыв", "приліт", "прилёт", "прилет"), 0.8),
    (EventType.OTHER, EventSubtype.BALLOON,
     ("малоразмерн.*шар", "воздушн.*шар", "аэростат", "balloon",
      "мвш", "мрш", "опасность по мвш", "тревога по мрш"), 0.8),
    (EventType.UAV_SIGHTING, EventSubtype.SHAHED,
     ("шахед", "шахеды", "shahed", "герань", "иранский дрон"), 0.85),
    (EventType.UAV_SIGHTING, EventSubtype.FPV,
     ("fpv", "фпв", "дрон-камикадзе", "камикадзе"), 0.75),
    (EventType.UAV_SIGHTING, EventSubtype.RECONNAISSANCE,
     ("разведывательный дрон", "разведдрон", "бпла", "дрон", "беспилотник", "uav",
      "ударний бп", "ударний дрон", "реактивн", "бп ", "бп\\b"), 0.65),
    (EventType.MISSILE_THREAT, EventSubtype.BALLISTIC,
     ("баллистическая ракета", "искандер", "баллистик", "ballistic"), 0.85),
    (EventType.MISSILE_THREAT, EventSubtype.CRUISE_MISSILE,
     ("крылат", "калибр", "х-101", "х101", "cruise missile", "ракет"), 0.8),
    (EventType.MISSILE_THREAT, EventSubtype.KAB,
     ("каб", "управляемая авиабомба", "керована авіабомб", "kab"), 0.8),
    (EventType.STRIKE, EventSubtype.UNKNOWN,
     ("прилёт", "прилет", "удар", "взрыв", "попадание", "разрушени"), 0.7),
    (EventType.MARITIME, EventSubtype.BEK,
    ("беки", "бэк", "беспилотное судно", "бплА на воде", "морское"), 0.8),
    (EventType.AIR_DEFENSE, EventSubtype.UNKNOWN,
     ("пво", "сбил", "сбиты", "перехват", "работа зениток"), 0.7),
]

# Service summaries are still shown in the feed, but never drawn on the map.
STOP_PHRASES = (
    "учения", "ученья", "уточняем", "сводк", "підсумк", "за ніч", "за сутки",
    "итоги", "еженедельный обзор", "тренировоч", "плановые работы", "проверка систем",
    "напоминаем", "дорогие друзья", "дорогие коллеги", "подписываемся",
    "канал тревог", "новые каналы", "не несём ответственности",
    "предыдущие региональные каналы", "включаем звук", "собственное производство",
    # Long retrospective battle reports and columnist posts are feed content,
    # not a current road-closure / bridge-closure designation.
    "оборонительная операция", "это сражение", "честь и хвала",
    "длился более", "интенсивность была", "предыдущем налёте",
    "два майора", "заслуженная радость",
    # Utility/infrastructure and retrospective news are feed content, not
    # active strikes even when they mention past shelling.
    "висока аварійність", "аварійність на всіх ланках", "комунальн",
    "знеструмлен", "електромереж", "енергетик", "графіки знеструмлень",
    "замерзли", "після російських обстрілів", "після обстрілів",
    "внаслідок обстріл", "залишивши людей", "джерело —",
    "відновили автомобільний рух", "відновили рух", "пошкодженим унаслідок",
    "тимчасовою схемою", "віцепрем'єр", "демонтували одну колію",
    "об'їзд пошкоджен", "заявили , що", "заявили, що",
    # Channel-advertising posts ask readers to subscribe to many channels.
    "подпишитесь", "подписывайтесь", "канал своего региона",
    "выберете канал", "другой город",
)

# "No fixations observed", "all quiet" and similar: remove existing map marks
# for the region and keep the message itself in the feed.
NO_MAP_CLEAR = (
    "не наблюдаем", "не зафиксирован", "не зафиксировано", "не зафиксированы",
    "фиксаций нет", "фиксации отсутствуют", "нет фиксаций", "не выявлен",
    "не обнаружен", "спокойно", "обстановка спокойн", "угроз нет", "угрозы нет",
    "рисков нет", "опасности нет", "сбитий нет", "сбитых нет",
    "по обстановке тихо", "обстановка тих", "пока тихо", "тревог нет",
)

# Partial "all quiet" reports: fixations remain in previously named places,
# so the existing marks for those places must stay on the map.
NO_MAP_PARTIAL = (
    "только ранее указан", "кроме ранее указан", "за исключением ранее",
    "кроме указанных", "помимо указанных",
)
# Fundraising notices, equipment requests and service announcements are feed
# content only. A bare mention of "БПЛА" in such a post must never draw a
# fixation marker on the map.
SERVICE_NOTICE_PHRASES = (
    "сумма сбора", "сбор будет проводиться", "сбор средств", "сбор будет",
    "общая сумма", "cloudtips", "т-банк", "тинькофф", "реквизиты",
    "перевод средств", "заявка на", "заявки от подразделений", "видео заявки",
    "распределяться оборудование", "доставка устройств", "объявление",
    "збир коштив", "сума збору", "переказ коштив",
)
MONEY_MARKS = (
    "рублей", "руб.", "₽", "грн", "гривень", "cloudtips", "т-банк",
    "тинькофф", "донат", "поддержать",
)

ALL_CLEAR = (
    "отбой", "отмена опасности", "всё чисто", "все чисто", "разрешение",
    "відбій", "скасовано", "знято тривогу",
)
AIR_ALERT = ("воздушная тревога", "воздушн.* тревог", "signal", "air raid",
             "тревог", "тривог", "небезпека", "загроз")
AIR_DEFENSE_WORDS = ("пво", "сбил", "сбиты", "перехват", "работа зениток",
                     "збит", "збито", "подавлен", "перехоплен")
# Only an explicit shootdown adds the "сбитие" backdrop. Defence readiness
# ("приведено в готовность", "отражение атаки") must not.
SHOOTDOWN_WORDS = ("збит", "сбил", "сбито", "перехоплен", "перехоплено",
                   "знищен", "уничтожен")
ROCKET_WORDS = ("ракет", "бомб", "каб", "крылат")

DIRECTION_DEGREES = {
    "север": 0, "юг": 180, "восток": 90, "запад": 270,
    "северо-восток": 45, "северо-запад": 315,
    "юго-восток": 135, "юго-запад": 225,
    "с": 0, "ю": 180, "в": 90, "з": 270,
    "св": 45, "сз": 315, "юв": 135, "юз": 225,
}

_DIRECTION_RE = re.compile(
    r"(?:направлении|направление|движ(?:ется|утся)|курс)\s+(?:на\s+)?"
    r"(северо-восток|северо-запад|юго-восток|юго-запад|север|восток|запад|юг|[сзюв]{1,3})",
    re.IGNORECASE,
)
_COUNT_RE = re.compile(r"\b(\d{1,2})\s*(?:дрон|шахед|ракет|бпла|беспилотник)", re.IGNORECASE)
_PUBLISHED_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}):(\d{2})\s*МСК", re.IGNORECASE)
_TARGET_RE = re.compile(r"курсом на\s+([А-Яа-яІіЇїЄєA-Za-z][А-Яа-яІіЇїЄєA-Za-z\-]{2,})", re.IGNORECASE)
_REAR_RE = re.compile(r"в\s+тыл|в\s+глуб[ьи]", re.IGNORECASE)
_DIRECTION_TARGETS_RE = re.compile(
    r"(?:в|по)\s+направлении\s+"
    r"([А-Яа-яЁёІіЇїЄєA-Za-z][А-Яа-яЁёІіЇїЄєA-Za-z\-]*"
    r"(?:\s*[-–—]\s*[А-Яа-яЁёІіЇїЄєA-Za-z][А-Яа-яЁёІіЇїЄєA-Za-z\-]*)*)",
    re.IGNORECASE,
)
_DISTRICT_RE = re.compile(
    r"([А-Яа-яЁёІіЇїЄє][А-Яа-яЁёІіЇїЄє\-]*\s+(?:район|р-н))", re.IGNORECASE
)


def _normalize_phrase(value: str) -> str:
    return normalize_text(value)


PATTERNS = tuple(
    (event_type, subtype, tuple(_normalize_phrase(word) for word in words), confidence)
    for event_type, subtype, words, confidence in PATTERNS
)
ALL_CLEAR = tuple(_normalize_phrase(word) for word in ALL_CLEAR)
AIR_ALERT = tuple(_normalize_phrase(word) for word in AIR_ALERT)
AIR_DEFENSE_WORDS = tuple(_normalize_phrase(word) for word in AIR_DEFENSE_WORDS)
ROCKET_WORDS = tuple(_normalize_phrase(word) for word in ROCKET_WORDS)
STOP_PHRASES = tuple(_normalize_phrase(word) for word in STOP_PHRASES)
NO_MAP_PARTIAL = tuple(_normalize_phrase(word) for word in NO_MAP_PARTIAL)
SERVICE_NOTICE_PHRASES = tuple(_normalize_phrase(word) for word in SERVICE_NOTICE_PHRASES)
MONEY_MARKS = tuple(_normalize_phrase(word) for word in MONEY_MARKS)


_LIVE_ALERT_RE = re.compile(
    r"опасность по|тревога по|ракетная опасность|воздушная тревога|"
    r"небезпека по|повітряна тривога|загроза|оголошено|бпла\s+курсом|"
    r"бпла\s+(?:летит|летить|движется|рухається|замечен|наближається)|"
    r"бпла\s*[—–-]\s*[а-яіїєґ]|підтверджень\s*:\s*\d|подтверждений\s*:\s*\d|"
    r"💥|вибух|взрыв|приліт|прилёт|прилет|"
    r"ракет\w*\s+(?:летит|летить|курсом)|фиксац\w*\s+бпла|"
    r" air raid|inbound|курсом на|в направлении|в напрямку",
    re.IGNORECASE,
)


def informational_flags(text: str) -> tuple[bool, bool]:
    """Return (feed_only, clear_region) for informational source messages."""
    lower = normalize_text(text)
    info_clear = any(phrase in lower for phrase in NO_MAP_CLEAR)
    if any(phrase in lower for phrase in NO_MAP_PARTIAL):
        info_clear = False
    info_only = any(phrase in lower for phrase in STOP_PHRASES)
    # Long multi-sentence news/articles without an explicit live-alert phrase
    # are informational, never a threat icon or territory shading.
    if (len(text or "") >= 220 and not _LIVE_ALERT_RE.search(text or "")
            and ((text or "").count(".") >= 2 or "«" in text or '"' in text)):
        info_only = True
    # Announcements/advertising with several links are not threat reports.
    if len(re.findall(r"https?://", text, re.IGNORECASE)) >= 3:
        info_only = True
    # A long list of @channel mentions is advertising, not a local alert.
    if len(re.findall(r"@[A-Za-z0-9_]{3,}", text)) >= 8:
        info_only = True
    # Fundraising / equipment notices contain money and a service phrase.
    # Require both: a real combat report may mention a number of drones.
    if any(phrase in lower for phrase in SERVICE_NOTICE_PHRASES) and any(
        mark in lower for mark in MONEY_MARKS
    ):
        info_only = True
    if lower.count("рублей") >= 3 or lower.count("грн") >= 3:
        info_only = True
    has_primary_threat = any(
        re.search(pattern, lower) for pattern in (
            "бпла", "fpv", "фпв", "бэк", "безэкипажн", "ракет", "шахед",
            "уаб", "уав", "мвш", "мрш", "вибух", "взрыв", "дрон", "нептун",
            "авиаци", "авиац", "обстріл", "обстрел",
        )
    )
    pvo_work = any(
        phrase in lower for phrase in ("работа пво", "пво работает", "работа зенит")
    ) and not has_primary_threat and not any(
        word in lower for word in ("сбит", "перехват", "уничтожен", "поразил")
    )
    return info_clear or info_only or pvo_work, info_clear


def parse_published(text: str) -> datetime | None:
    match = _PUBLISHED_RE.search(text)
    if not match:
        return None
    day, month, year, hour, minute = (int(value) for value in match.groups())
    try:
        return datetime(year, month, day, hour, minute, tzinfo=timezone(timedelta(hours=3)))
    except ValueError:
        return None


def _bearing_between(start: tuple[float, float], end: tuple[float, float]) -> float:
    """Degrees clockwise from north between two coordinates."""
    lat1, lon1 = map(math.radians, start)
    lat2, lon2 = map(math.radians, end)
    delta = lon2 - lon1
    y = math.sin(delta) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(delta)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _location(text: str, default_country: Country, region_hint: str = "") -> dict:
    """Resolve the most specific location mentioned in a message.

    A named district/city wins over the region centre so that icons and shading
    land on the actual locality instead of the middle of the oblast.
    """
    prefer_country = default_country.value if default_country != Country.OTHER else None
    located = find_region(text)
    explicit_region = canonical_region(located[0]) if located else ""
    hint = region_hint or explicit_region or None
    district = find_district(text, hint, prefer_country=prefer_country)
    if district and explicit_region and canonical_region(district.region) != explicit_region:
        # "Новая Полтавка, Очеретино ДНР" must not become Полтавский район in
        # Омская область just because the district stem "полтав" matched.
        district = None
    localities = find_named_localities(text, hint)
    # «Піски (Запоріжжя)»: a parenthetical city disambiguates same-named
    # villages inside one oblast — prefer the candidate nearest that city.
    paren = re.search(r"\(([А-Яа-яІіЇїЄєA-Za-z\-]{4,})\)", text)
    if paren and localities:
        from .gazetteer import phonetic_key
        anchor = geocode_point(paren.group(1), hint or (located[0] if located else None), prefer_country)
        if anchor is not None:
            localities.sort(
                key=lambda item: (
                    math.hypot(item[0].lat - anchor[0], item[0].lon - anchor[1]),
                    item[1],
                )
            )
            deduped: list[tuple] = []
            seen_keys: set[str] = set()
            for item in localities:
                key = phonetic_key(item[0].name)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                deduped.append(item)
            localities = deduped
            # The world city index may hold the same village at more accurate
            # coordinates than the coarse GeoNames settlement index.
            city_hint = find_city_in_text(
                text, prefer_country, hint or (located[0] if located else None)
            )
            if city_hint is not None and localities:
                from .gazetteer import Locality
                if phonetic_key(city_hint.name) == phonetic_key(localities[0][0].name):
                    d_city = math.hypot(city_hint.lat - anchor[0], city_hint.lon - anchor[1])
                    d_loc = math.hypot(localities[0][0].lat - anchor[0],
                                       localities[0][0].lon - anchor[1])
                    if d_city < d_loc:
                        localities = [(Locality(
                            city_hint.name, (city_hint.name,),
                            hint or (located[0] if located else None), "",
                            city_hint.lat, city_hint.lon,
                        ), localities[0][1])]
    if (
        localities and district
        and canonical_region(district.region) != canonical_region(localities[0][0].region)
    ):
        # "Луганск Алчевск ... Фиксации бпла Михайловка" must not land on
        # Михайловский район Рязанской области just because the stem matched.
        district = None
    place = find_place(text)
    nearby = re.search(
        r"и\s+близлежащ|и\s+ближайш|та\s+прилегл", text, re.IGNORECASE
    )
    if localities and nearby:
        # «Уютное Витино ... Евпатория и близлежащие»: the locality named
        # immediately before the phrase anchors the cluster, not an incidental
        # smaller village listed earlier.
        before = [item for item in localities if item[1] < nearby.start()]
        if before:
            localities = [max(before, key=lambda item: item[1])]
    if localities:
        locality = localities[0][0]
        region = canonical_region(locality.region)
        country = Country(country_for_region(region, Country.RU.value))
        return {
            "country": country, "region": region,
            "lat": locality.lat, "lon": locality.lon,
            "district": district.name if district and normalize_text(district.region) == normalize_text(region) else locality.district,
            "scope": "city",
        }
    city = find_city_in_text(text, prefer_country, hint or (located[0] if located else None))
    if district:
        region = canonical_region(district.region)
        country = Country(country_for_region(region, Country.RU.value))
        if place and canonical_region(place.region) == region:
            lat, lon = place.lat, place.lon
        else:
            lat, lon = district.lat, district.lon
        return {
            "country": country, "region": region, "lat": lat, "lon": lon,
            "district": district.name, "scope": "district",
        }
    if city:
        region = located[0] if located else ""
        country = Country(country_for_region(region, default_country.value)) if region else (
            Country(city.country) if city.country in ("RU", "UA") else default_country
        )
        return {
            "country": country, "region": region,
            "lat": city.lat, "lon": city.lon,
            "district": "", "scope": "city", "city": city,
        }
    if place:
        region = canonical_region(place.region)
        return {
            "country": Country(place.country), "region": region,
            "lat": place.lat, "lon": place.lon,
            "district": "", "scope": "city",
        }
    if located:
        return {
            "country": default_country, "region": located[0],
            "lat": located[1], "lon": located[2],
            "district": "", "scope": "oblast",
        }
    return {
        "country": default_country, "region": "", "lat": None, "lon": None,
        "district": "", "scope": "oblast",
    }


def _informational_event(
    text: str,
    *,
    source: str,
    source_url: str,
    default_country: Country,
    timestamp: datetime | None,
    published: datetime | None,
    clear_region: bool,
    region_hint: str = "",
) -> RawEvent:
    """A feed-only message: never drawn, optionally clears the region on the map."""
    location = _location(text, default_country, region_hint)
    country, region, lat, lon = (
        location["country"], location["region"], location["lat"], location["lon"]
    )
    metadata = {
        "scope": location["scope"],
        "informational": True,
        "no_map": True,
    }
    if clear_region:
        metadata["clear_region"] = True
    return RawEvent(
        event_type=EventType.OTHER,
        subtype=EventSubtype.UNKNOWN,
        country=country,
        region=region,
        lat=lat if lat is not None else 0.0,
        lon=lon if lon is not None else 0.0,
        description=text[:400],
        source=source,
        source_url=source_url,
        confidence=0.5,
        timestamp=published or timestamp or datetime.now(timezone.utc),
        raw_text=text,
        metadata=metadata,
    )


def extract_event(
    text: str,
    source: str,
    source_url: str = "",
    default_country: Country = Country.OTHER,
    timestamp: datetime | None = None,
    region_hint: str = "",
) -> RawEvent | None:
    """Extract one event from a message using chain templates, then keyword rules."""
    if not text or not text.strip():
        return None

    lower = normalize_text(text)
    # radar-map.ru mirrors Telegram channels but keeps Russian defaults;
    # a known Ukrainian channel must still geocode inside Ukraine.
    ua_sources = (
        "kpszsu", "monitor_uk", "eradarrua", "povitryanatrivogaaa",
        "deepstateua", "ukrpravda_news", "suspilnenews", "truexanewsua",
        "neptun.in.ua", "bplaalert", "alerts.com.ua", "svo_lbs",
    )
    if default_country == Country.RU and (
        any(token in (source or "").lower() for token in ua_sources)
        or re.search(r"страна:\s*ua\b|country:\s*ua\b", text, re.IGNORECASE)
    ):
        default_country = Country.UA
    published = parse_published(text)
    info_only, info_clear = informational_flags(text)
    if info_only:
        return _informational_event(
            text,
            source=source,
            source_url=source_url,
            default_country=default_country,
            timestamp=timestamp,
            published=published,
            clear_region=info_clear,
            region_hint=region_hint,
        )
    prefer_country = default_country.value if default_country != Country.OTHER else None
    # Strip oblast/region names before locality lookup: "Запорожская область"
    # must never become a locality marker (e.g. historic "Александровск" with
    # alias "Запорожье"), while raw_text keeps the original source wording.
    from .gazetteer import find_explicit_regions
    explicit_regions = find_explicit_regions(text)
    cleaned = text
    for name in set(explicit_regions):
        if len(name) >= 5:
            cleaned = re.sub(re.escape(name), " ", cleaned, flags=re.IGNORECASE)
    location = _location(
        cleaned, default_country,
        region_hint or (explicit_regions[0] if explicit_regions else ""),
    )
    country, region, lat, lon = (
        location["country"], location["region"], location["lat"], location["lon"]
    )
    metadata: dict = {"scope": location["scope"]}
    if location["district"]:
        metadata["district"] = location["district"]
    locations = find_locations(cleaned, region, prefer_country=prefer_country)
    city = location.get("city")
    if city and not any(item["name"] == city.name for item in locations):
        locations.insert(0, {
            "type": "locality", "name": city.name,
            "district": location["district"], "region": region or city.country,
            "lat": city.lat, "lon": city.lon,
        })
    if locations:
        metadata["locations"] = locations

    # A report can name the threatened area and, separately, the area whose
    # aviation/UAV is heading there. The icon belongs to the origin ("в районе
    # Житомира", "Беловодск ЛНР"), arrows point to the listed destinations.
    ordered = find_explicit_regions_in_order(text)
    aviation_focus = bool(
        re.search(r"авиация\s+врага\s+в\s+районе|авиация\s+в\s+районе", lower)
    )
    forward = bool(
        re.search(r"и\s+далее|в\s+направлении|в\s+тыл|в\s+глубь", lower)
    )
    if ordered and len(ordered) >= 2 and (aviation_focus or forward):
        primary = ordered[0][0]
        if aviation_focus:
            area = re.search(
                r"в\s+районе\s+([А-Яа-яЁёІіЇїЄєA-Za-z\-]+)", text, re.IGNORECASE
            )
            if area:
                token = normalize_text(area.group(1))
                for name in RU_REGION_CENTRES:
                    stem = normalize_text(name).split()[0][:6]
                    if len(stem) >= 4 and (stem in token or token in stem):
                        primary = name
                        break
        if primary in RU_REGION_CENTRES:
            region = primary
            lat, lon = RU_REGION_CENTRES[primary]
            country = Country(country_for_region(primary, default_country.value))
            ordered_locations = find_locations(text, primary, prefer_country=prefer_country)
            if ordered_locations:
                locations = ordered_locations
                lat, lon = ordered_locations[0]["lat"], ordered_locations[0]["lon"]
                metadata["locations"] = locations
                metadata["scope"] = "district"
                metadata["district"] = ordered_locations[0]["name"]
            else:
                metadata["scope"] = "oblast"
                metadata.pop("district", None)
            metadata["aviation_focus"] = aviation_focus

    direction = _DIRECTION_RE.search(lower)
    if direction:
        word = direction.group(1)
        metadata["direction"] = word
        if word in DIRECTION_DEGREES:
            metadata["direction_deg"] = DIRECTION_DEGREES[word]
    count = _COUNT_RE.search(lower)
    if count:
        metadata["count"] = int(count.group(1))
    district = _DISTRICT_RE.search(text)
    if district and not any(
        word in district.group(1).lower() for word in (
            "второй", "первый", "третий", "очередн", "центральн", "указан",
        )
    ):
        metadata.setdefault("district", district.group(1))
        metadata["scope"] = "district"
    target = _TARGET_RE.search(text)
    if target:
        metadata["target"] = target.group(1)
        coords = geocode_point(target.group(1), region, prefer_country)
        if coords:
            metadata["target_lat"], metadata["target_lon"] = coords
    source_regions = [
        (name, (RU_REGION_CENTRES.get(name) or (0, 0)))
        for name in find_explicit_regions(text)
        if name in RU_REGION_CENTRES and name != region
    ]

    direction_targets = _DIRECTION_TARGETS_RE.findall(text)
    resolved_targets: list[dict] = []
    if direction_targets:
        for phrase in direction_targets:
            for name in re.split(r"\s*[-–—]\s*", phrase):
                name = name.strip()
                coords = geocode_point(name, region, prefer_country)
                if coords:
                    resolved_targets.append({"name": name, "lat": coords[0], "lon": coords[1]})
        if resolved_targets:
            metadata["direction_targets"] = resolved_targets
            metadata.setdefault("target", resolved_targets[0]["name"])
            metadata.setdefault("target_lat", resolved_targets[0]["lat"])
            metadata.setdefault("target_lon", resolved_targets[0]["lon"])
    # Universal rule: when a report names an area of interest plus other
    # territories ("Беловодск ЛНР ... в направлении Ростовская область",
    # "Авиация врага в районе Житомира ... ЛДНР Курская область"), the arrow
    # must point from the marked place to every other named territory.
    if not resolved_targets and source_regions and region:
        resolved_targets = [
            {
                "name": name,
                "lat": float(point[0]),
                "lon": float(point[1]),
            }
            for name, point in source_regions
            if name != region
        ]
        if resolved_targets:
            metadata["direction_targets"] = resolved_targets
            metadata.setdefault("target", resolved_targets[0]["name"])
            metadata.setdefault("target_lat", resolved_targets[0]["lat"])
            metadata.setdefault("target_lon", resolved_targets[0]["lon"])

    if _REAR_RE.search(text):
        # "далее в тыл": the beam follows the chain of named settlements,
        # from the first one towards the deeper ones.
        points = [
            (float(item["lat"]), float(item["lon"]))
            for item in locations
            if isinstance(item.get("lat"), (int, float))
            and isinstance(item.get("lon"), (int, float))
        ]
        metadata["direction_rear"] = True
        if points:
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
            metadata.setdefault("direction_deg", round(_bearing_between(points[0], points[-1]), 1))
        else:
            # Away from the Ukrainian border for Russian markers; deeper into
            # Ukraine (west) for Ukrainian ones.
            metadata.setdefault("direction_deg", 90.0 if country == Country.RU else 270.0)

    chain = match_chain(text)
    if chain:
        rule = chain.rule
        cancelling = chain.phase == "cancel" or any(word in lower for word in ALL_CLEAR)
        fade = rule.fade
        ttl = 30
        if rule.key in {
            "uav_area_alert", "uav_district_danger", "danger_icon",
            "attention_area", "attention_icon", "bek_fix",
        }:
            fade, ttl = "status_timeout", 90
        metadata.update({
            "chain_type": rule.key,
            "chain_phase": chain.phase,
            "fade": fade,
            "fade_ttl": ttl,
        })
        if cancelling:
            metadata["cancellation"] = True
        if (
            rule.event_type == EventType.AIR_DEFENSE
            and not cancelling
            and (rule.defense_target or any(word in lower for word in AIR_DEFENSE_WORDS))
        ):
            # "Силы приведены в готовность" in a rocket-danger message is not
            # air-defence work: a threat icon must not get a shootdown badge.
            metadata["air_defense"] = True
            metadata["defense_target"] = (
                "rocket" if any(word in lower for word in ROCKET_WORDS) else rule.defense_target or "uav"
            )
            metadata["defense_work"] = True
        event_type = EventType.AIR_DEFENSE if cancelling else rule.event_type
        subtype = EventSubtype.UNKNOWN if cancelling else rule.subtype
        if not cancelling and rule.key == "pvo":
            # Air-defence work is drawn behind the intercepted threat icon.
            for candidate_type, candidate_sub, keywords, _ in PATTERNS:
                if candidate_type == EventType.AIR_DEFENSE:
                    continue
                if any(re.search(keyword, lower) for keyword in keywords):
                    event_type, subtype = candidate_type, candidate_sub
                    break
        if (
            not cancelling and event_type != EventType.AIR_DEFENSE
            and (any(word in lower for word in SHOOTDOWN_WORDS)
                 or any(word in lower for word in AIR_DEFENSE_WORDS))
        ):
            # «Сбитие / работа ПВО» is a backdrop badge beneath the primary
            # БПЛА/FPV/УАБ/БЭК/ракета/авиация/МВШ/ПКР icon, never its replacement.
            metadata["air_defense"] = True
            metadata["defense_work"] = True
            metadata["defense_target"] = (
                "rocket" if any(word in lower for word in ROCKET_WORDS) else "uav"
            )
        confidence = 0.85 if chain.phase == "start" else 0.9
    else:
        cancelling = any(word in lower for word in ALL_CLEAR)
        event_type: EventType | None
        subtype: EventSubtype | None
        confidence: float
        if cancelling:
            event_type, subtype, confidence = EventType.AIR_DEFENSE, EventSubtype.UNKNOWN, 0.6
            metadata["fade"] = "explicit"
        else:
            event_type, subtype, confidence = None, None, 0.0
            for candidate_type, candidate_sub, keywords, candidate_conf in PATTERNS:
                if any(re.search(kw, lower) for kw in keywords):
                    event_type, subtype, confidence = candidate_type, candidate_sub, candidate_conf
                    break
            maritime_keywords = ['беки', 'бэк', 'морское', 'беспилотное судно']
            if any(re.search(kw, lower) for kw in maritime_keywords):
                event_type = EventType.MARITIME
                subtype = EventSubtype.BEK
                confidence = max(confidence, 0.8)
            elif event_type is None:
                if any(re.search(pattern, lower) for pattern in AIR_ALERT):
                    event_type, subtype, confidence = EventType.AIR_RAID_ALERT, EventSubtype.UNKNOWN, 0.6
                else:
                    # Anything that is not a fixation, danger or alert is still
                    # a source message: show it in the feed, never on the map.
                    return _informational_event(
                        text,
                        source=source,
                        source_url=source_url,
                        default_country=default_country,
                        timestamp=timestamp,
                        published=published,
                        clear_region=False,
                    )
            if event_type == EventType.AIR_RAID_ALERT:
                metadata["fade"] = "status_timeout"
                metadata["fade_ttl"] = 90
            defense = any(word in lower for word in AIR_DEFENSE_WORDS)
            if (
                any(word in lower for word in SHOOTDOWN_WORDS)
                and event_type != EventType.AIR_DEFENSE
            ):
                metadata["air_defense"] = True
                metadata["defense_target"] = (
                    "rocket" if any(word in lower for word in ROCKET_WORDS) else "uav"
                )
                metadata["defense_work"] = True
                metadata["fade"] = "timeout"
            elif defense and event_type != EventType.AIR_DEFENSE:
                # ПВО work is a backdrop badge on top of the primary designation
                # (БПЛА/FPV/УАБ/БЭК/ракета/авиация/МВШ/ПКР), never replacing it.
                metadata["air_defense"] = True
                metadata["defense_work"] = True
                metadata["defense_target"] = (
                    "rocket" if any(word in lower for word in ROCKET_WORDS) else "uav"
                )
                metadata["fade"] = "timeout"
            else:
                metadata["fade"] = "explicit"

    if subtype is None:
        return None
    if cancelling:
        metadata["cancellation"] = True
        metadata["no_map"] = True
        metadata["clear_region"] = True
        if "ракет" in lower or "авиацион" in lower:
            metadata["cancel_threat"] = "missile"
        elif "уаб" in lower or "авиабомб" in lower:
            metadata["cancel_threat"] = "cab"
        elif "арт" in lower or "обстрел" in lower:
            metadata["cancel_threat"] = "artillery"
        elif "бэк" in lower or "безэкипажн" in lower:
            metadata["cancel_threat"] = "maritime"
        elif "бпла" in lower or "дрон" in lower or "беспилотник" in lower or "відбій" in lower or "тривог" in lower:
            metadata["cancel_threat"] = "uav"
        if any(word in lower for word in (
            "по всем ранее объявленным регионам", "все регионы", "по всей стране",
        )):
            metadata["cancel_all"] = True

    return RawEvent(
        event_type=event_type,
        subtype=subtype,
        country=country,
        region=region,
        lat=lat,
        lon=lon,
        description=text[:400],
        source=source,
        source_url=source_url,
        confidence=confidence,
        timestamp=published or timestamp or datetime.now(timezone.utc),
        raw_text=text,
        metadata=metadata,
    )
