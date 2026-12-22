"""Rendered map state published by a source (not a raw message).

Sources such as radar-map.ru expose the zones and markers they
currently draw. Consuming that layer is closer to the reference behaviour than
reconstructing the situation from every historical message.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class StateMarker:
    source: str
    geo_key: str          # "RU|Белгородская область|" or "RU|Ростовская область|Тацинский район"
    threat: str           # uav | rocket | cab | air_defense | attention | fire | ...
    scope: str            # oblast | district
    region: str = ""
    district: str = ""
    lat: float | None = None
    lon: float | None = None
    stamp: datetime | None = None
    confidence: float = 0.7
    label: str = ""
    fade_ttl: float = 0.0   # linear fade window in minutes (0 = no linear fade)
    fade_tau: float = 0.0   # exponential decay constant in minutes
    base_opacity: float = 1.0
    extra: dict = field(default_factory=dict)
