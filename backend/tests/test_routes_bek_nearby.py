"""Regression tests for route corridors, «и близлежащие» and БЭК designation."""

from __future__ import annotations

from datetime import datetime, timezone

from app.nlp.extractor import extract_event
from app.normalization import normalize
from app.schemas import Country, EventSubtype, EventType

NOW = datetime.now(timezone.utc)


def _process(text: str, source: str, country: Country = Country.RU):
    raw = extract_event(text, source=source, default_country=country, timestamp=NOW)
    assert raw is not None
    return normalize(raw)


def test_route_between_two_localities_follows_road_bends():
    text = (
        "Опасность по БПЛА · Запорожская область\n"
        "telegram:@lpr1_treugolnik · 28.12.2026 09:30 МСК\n"
        "Трасса Новобогдановка -Мелитополь Опасность по БПЛА Запорожская область РФ\n\n"
        "Сообщений от источников: 2\nСтрана: RU\nУверенность: 95%"
    )
    ev = _process(text, "telegram:@lpr1_treugolnik")
    line = (ev.metadata or {}).get("route_line")
    assert line is not None
    coords = line["coords"]
    # Real road has intermediate bends, not a 2-point straight segment.
    assert len(coords) >= 5
    assert any(abs(coords[i][1] - 35.36) > 0.03 for i in range(1, len(coords) - 1))
    assert "Новобогда" in line["name"] and "Мелитополь" in line["name"]
    locations = (ev.metadata or {}).get("locations") or []
    names = {item["name"] for item in locations}
    assert "Мелитополь" in names
    assert any("Новобогда" in name for name in names)


def test_route_in_direction_stays_in_target_region_and_follows_road():
    text = (
        "Опасность по БПЛА · Запорожская область\n"
        "...трасса в направлении Мелитополь"
    )
    ev = _process(text, "telegram:@lpr1_treugolnik")
    line = (ev.metadata or {}).get("route_line")
    assert line is not None
    assert len(line["coords"]) >= 4
    assert "Мелитополь" in line["name"] or "Т-0408" in line["name"]

    crimea = _process(
        "Опасность по БПЛА · Республика Крым\nТрасса Р-28 в направлении Феодосия",
        "radar-map.ru",
    )
    line2 = (crimea.metadata or {}).get("route_line")
    assert line2 is not None
    assert len(line2["coords"]) >= 4
    assert "Р-28" in line2["name"] or "Р28" in line2["name"]
    # Segment ordered from the LBS side toward Feodosia (45.03, 35.38).
    assert abs(line2["coords"][-1][0] - 45.03) < 0.08
    assert abs(line2["coords"][-1][1] - 35.38) < 0.08


def test_nearby_districts_mark_neighbours_without_route_line():
    text = (
        "Опасность по БПЛА · Краснодарский край\n"
        "radar-map.ru · 28.12.2026 09:36 МСК\n"
        "28.12.2026 09:36 МСК Геленджик и близлежащие Опасность по БПЛА Краснодарский край\n\n"
        "Сообщений от источников: 1\nСтрана: RU\nУверенность: 70%"
    )
    ev = _process(text, "radar-map.ru")
    assert (ev.metadata or {}).get("route_line") is None
    assert abs(ev.lat - 44.5801) < 0.01 and abs(ev.lon - 38.0665) < 0.01
    names = {item["name"] for item in (ev.metadata or {}).get("locations") or []}
    assert "Геленджик" in names
    # Districts sharing a border with городской округ Геленджик.
    assert "Абинский район" in names
    assert "Северский район" in names
    assert "Крымский район" in names
    assert "городской округ Новороссийск" in names
    assert "Туапсинский район" in names


def test_bek_with_fpv_payload_is_maritime_in_sea_without_route():
    text = (
        "FPV-дрон · Республика Крым\n"
        "radar-map.ru:lpr1_treugolnik · 28.12.2026 09:21 МСК\n"
        "Ленинский район Керченский полуостров Керчь Крымский Мост "
        "Опасность по Бэк с Фпв Республика Крым\n\n"
        "Сообщений от источников: 3\nСтрана: RU\nУверенность: 100%"
    )
    ev = _process(text, "radar-map.ru:lpr1_treugolnik")
    assert ev.event_type == EventType.MARITIME
    assert ev.subtype == EventSubtype.BEK
    assert (ev.metadata or {}).get("no_map") is None
    assert (ev.metadata or {}).get("route_line") is None
    sea = (ev.metadata or {}).get("sea_point")
    assert sea is not None
    # Water just south of Kerch / Kerch Strait, not on the city itself.
    assert 45.15 < sea["lat"] < 45.45
    assert 36.25 < sea["lon"] < 36.75
    assert abs(ev.lat - sea["lat"]) < 1e-6 and abs(ev.lon - sea["lon"]) < 1e-6
    # No land locality/region markers for a maritime БЭК report.
    assert not (ev.metadata or {}).get("locations")
    assert not (ev.metadata or {}).get("regions")


def test_bek_fragmented_locality_list_is_placed_on_water():
    text = (
        "БЭК · Республика Крым\n"
        "telegram:@lpr1_treugolnik · 28.12.2026 09:21 МСК\n"
        "Ленинский район\nКерченский полуостров\nКерчь\nКрымский Мост\n"
        "Опасность по Бэк с Фпв Республика Крым\n\n"
        "Сообщений от источников: 4\nСтрана: RU\nУверенность: 95%"
    )
    ev = _process(text, "telegram:@lpr1_treugolnik")
    assert ev.event_type == EventType.MARITIME
    assert ev.subtype == EventSubtype.BEK
    sea = (ev.metadata or {}).get("sea_point")
    assert sea is not None
    # Kerch Strait / Black Sea near Kerch, not the land point near Alushta.
    assert 45.15 < sea["lat"] < 45.45 and 36.25 < sea["lon"] < 36.75


def test_neptun_bpla_fixations_land_on_named_localities():
    cases = [
        ("БпЛА — Письменне, Дніпропетровська область. Підтверджень: 1.",
         "radar-map.ru:neptun.in.ua", 48.20267, 35.80209),
        ("Фиксация БПЛА · Днепропетровская область, Vasylkivka",
         "radar-map.ru:neptun.in.ua", 48.2082, 36.0221),
        ("БпЛА — Павлоград, Дніпропетровська область. Підтверджень: 1.",
         "radar-map.ru:neptun.in.ua", 48.5321, 35.8688),
        ("БпЛА — Юріївка, Дніпропетровська область. Підтверджень: 1.",
         "radar-map.ru:neptun.in.ua", 48.7432, 36.0169),
    ]
    for body, source, lat, lon in cases:
        text = (
            "БПЛА (фиксация) · Днепропетровская область\n"
            "neptun.in.ua · 28.12.2026 10:25 МСК\n"
            f"{body}\n\nСообщений от источников: 1\nСтрана: UA\nУверенность: 70%"
        )
        ev = _process(text, source, Country.RU)
        assert ev.event_type == EventType.UAV_SIGHTING
        assert not (ev.metadata or {}).get("no_map")
        assert not (ev.metadata or {}).get("informational")
        assert abs(ev.lat - lat) < 0.02 and abs(ev.lon - lon) < 0.02, body
        # No swapped/duplicate icon for the same settlement under another spelling.
        locations = (ev.metadata or {}).get("locations") or []
        assert len(locations) <= 1, (body, locations)


def test_route_along_trassa_between_crimean_villages():
    text = (
        "БПЛА (фиксация) · Республика Крым\n"
        "radar-map.ru:lpr1_treugolnik · 28.12.2026 10:40 МСК\n"
        "Межводное- Черноморское Вдоль трассы фиксация БПЛА Республика Крым\n\n"
        "Сообщений от источников: 2\nСтрана: RU\nУверенность: 95%"
    )
    ev = _process(text, "radar-map.ru:lpr1_treugolnik")
    line = (ev.metadata or {}).get("route_line")
    assert line is not None
    assert "Межводное" in line["name"] and "Черноморское" in line["name"]
    # Real road bends, not a 2-point straight line.
    assert len(line["coords"]) >= 5
    assert abs(line["coords"][0][0] - 45.5875) < 0.01
    assert abs(line["coords"][-1][1] - 32.6978) < 0.02
    names = {item["name"] for item in (ev.metadata or {}).get("locations") or []}
    assert "Межводное" in names and "Черноморское" in names
    assert "Фрайдорф" not in names


def test_chernomorskoe_uses_exact_village_not_oblast_centre():
    text = (
        "Опасность по БПЛА · Автономная Республика Крым\n"
        "radar-map.ru · 28.12.2026 10:38 МСК\n"
        "28.12.2026 10:38 МСК Черноморское Опасность по БПЛА Республика Крым\n\n"
        "Сообщений от источников: 1\nСтрана: RU\nУверенность: 70%"
    )
    ev = _process(text, "radar-map.ru")
    assert abs(ev.lat - 45.50657) < 0.02 and abs(ev.lon - 32.69776) < 0.02
    assert (ev.metadata or {}).get("route_line") is None
    assert [x["name"] for x in (ev.metadata or {}).get("locations") or []] == ["Черноморское"]


def test_novodanilivka_has_no_distant_duplicate_marker():
    text = (
        "БПЛА (фиксация) · Запорожская область\n"
        "neptun.in.ua · 28.12.2026 10:30 МСК\n"
        "БпЛА — Новоданилівка, Запорізька область. Підтверджень: 2.\n\n"
        "Сообщений от источников: 1\nСтрана: UA\nУверенность: 70%"
    )
    ev = _process(text, "radar-map.ru:neptun.in.ua", Country.RU)
    assert abs(ev.lat - 46.6457) < 0.02 and abs(ev.lon - 35.0249) < 0.02
    assert [x["name"] for x in (ev.metadata or {}).get("locations") or []] == ["Новоданилівка"]


def test_explosion_report_is_strike_at_named_locality():
    text = (
        "Информационное сообщение\n"
        "29.12.2026 09:10 МСК\n"
        "Николаевская область\n"
        "💥 Вознесенськ/р-н (Миколаївщина) - вибухи...\n\n"
        "Сообщений от источников: 2\nСтрана: UA\nУверенность: 80%"
    )
    ev = _process(text, "telegram:@suspilnenews", Country.RU)
    assert ev.event_type == EventType.STRIKE
    assert not (ev.metadata or {}).get("no_map")
    assert not (ev.metadata or {}).get("informational")
    assert abs(ev.lat - 47.5622) < 0.02 and abs(ev.lon - 31.336) < 0.02
    names = {x["name"] for x in (ev.metadata or {}).get("locations") or []}
    assert names <= {"Вознесенськ", "Voznesensk"}


def test_air_defense_backdrop_is_added_to_primary_designations():
    for text, expected_kind in (
        ("Фиксация БПЛА и работа ПВО в Харьковской области, сбито 3 дрона", "uav"),
        ("Опасность по Бэк с Фпв Керчь работа ПВО", "uav"),
        ("Ракетная опасность · работа ПВО, сбита крылатая ракета в Харьковской области", "rocket"),
    ):
        ev = _process(text, "test")
        meta = ev.metadata or {}
        assert not meta.get("no_map"), text
        assert meta.get("air_defense") is True, text
        assert meta.get("defense_work") is True, text
        assert meta.get("defense_target") == expected_kind, text


def test_road_between_chaplynka_and_novoalekseevka():
    text = (
        "Опасность по БПЛА · Херсонская область\n"
        "telegram:@lpr1_treugolnik · 29.12.2026 08:59 МСК\n"
        "дорога Чаплынка - Новоалексеевка Херсонская область РФ опасность по БПЛА\n\n"
        "Сообщений от источников: 8\nСтрана: RU\nУверенность: 100%"
    )
    ev = _process(text, "telegram:@lpr1_treugolnik")
    line = (ev.metadata or {}).get("route_line")
    assert line is not None
    assert "Чаплынка" in line["name"] and "Новоалексеевка" in line["name"]
    assert len(line["coords"]) >= 5
    assert abs(line["coords"][0][0] - 46.3645) < 0.02
    assert abs(line["coords"][-1][1] - 34.6458) < 0.02
    names = {x["name"] for x in (ev.metadata or {}).get("locations") or []}
    assert "Чаплынка" in names and "Новоалексеевка" in names
    assert "Чаплынский район" not in names


def test_fixations_snap_to_exact_named_locality():
    from app.schemas import EventSubtype, RawEvent

    cases = [
        ("FPV-дрон — Корабел, Херсонська область. Підтверджень: 1.",
         (46.6265, 32.4445), 46.6188, 32.5796),
        ("Фиксация БПЛА · Кировоградская область, Vilshanka",
         (48.1403, 30.16), 48.2342, 30.8728),
        ("Фиксация БПЛА · Днепропетровская область, Nikopol",
         (47.525, 34.36), 47.5683, 34.3913),
    ]
    for text, radar, lat, lon in cases:
        raw = RawEvent(
            event_type=EventType.UAV_SIGHTING,
            subtype=EventSubtype.RECONNAISSANCE,
            country=Country.UA, region="", lat=radar[0], lon=radar[1],
            source="neptun.in.ua", raw_text=text,
            metadata={"geo_source": True}, timestamp=NOW, confidence=0.7,
        )
        ev = normalize(raw)
        assert abs(ev.lat - lat) < 0.01 and abs(ev.lon - lon) < 0.01, text


def test_state_layer_markers_snap_to_named_place():
    from app.database import SessionLocal, Base, engine
    from app.models import StateRow
    from app.repository import EventRepository

    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        db.add(StateRow(
            source="neptun.in.ua", geo_key="UA|Киевская область|Brovary",
            threat="uav", scope="district", region="Киевская область",
            district="Brovary", lat=50.60547, lon=30.98553,
            stamp=NOW, fade_ttl=30.0,
        ))
        db.add(StateRow(
            source="neptun.in.ua", geo_key="UA|Черниговская область|Chernihiv",
            threat="uav", scope="district", region="Черниговская область",
            district="Chernihiv", lat=51.40513, lon=30.80154,
            stamp=NOW, fade_ttl=30.0,
        ))
        db.commit()
        events = EventRepository(db)._state_events()
        by_district = {e.metadata.get("district"): e for e in events}
        assert abs(by_district["Brovary"].lat - 50.511) < 0.01
        assert abs(by_district["Brovary"].lon - 30.7911) < 0.01
        assert abs(by_district["Chernihiv"].lat - 51.5054) < 0.01
        assert abs(by_district["Chernihiv"].lon - 31.2866) < 0.01


def test_bek_cancellation_targets_maritime_markers():
    from app.database import SessionLocal, Base, engine
    from app.repository import EventRepository
    from app.schemas import EventStatus

    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        repo = EventRepository(db)
        start = _process(
            "БЭК · Республика Крым\nОпасность по Бэк с Фпв Керчь Республика Крым",
            "telegram:@lpr1_treugolnik",
        )
        repo.ingest(start)
        cancel = _process(
            "Отбой опасности по БЭК Республика Крым",
            "telegram:@lpr1_treugolnik",
        )
        assert cancel.metadata.get("cancellation") is True
        assert cancel.metadata.get("cancel_threat") == "maritime"
        repo.ingest(cancel)
        rows = repo.db.query(__import__("app.models", fromlist=["EventRow"]).EventRow).all()
        active_beks = [
            row for row in rows
            if row.status == EventStatus.ACTIVE.value and row.subtype == EventSubtype.BEK.value
        ]
        assert active_beks == []
