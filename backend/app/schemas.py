"""Pydantic schemas — the internal event model shared by all ingestors and the API."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator


class EventType(str, Enum):
    AIR_RAID_ALERT = "air_raid_alert"
    UAV_SIGHTING = "uav_sighting"
    MISSILE_THREAT = "missile_threat"
    AIR_DEFENSE = "air_defense"
    MARITIME = "maritime"
    STRIKE = "strike"
    OTHER = "other"


class EventSubtype(str, Enum):
    SHAHED = "shahed"
    RECONNAISSANCE = "reconnaissance"
    FPV = "fpv"
    CRUISE_MISSILE = "cruise_missile"
    BALLISTIC = "ballistic"
    KAB = "kab"
    BALLOON = "balloon"
    ARTILLERY = "artillery"
    AIRPORT_CLOSED = "airport_closed"
    BRIDGE_CLOSED = "bridge_closed"
    BEK = "bek"
    UNKNOWN = "unknown"


class Country(str, Enum):
    UA = "UA"
    RU = "RU"
    OTHER = "OTHER"


class EventStatus(str, Enum):
    ACTIVE = "active"
    FADED = "faded"
    CANCELLED = "cancelled"


class Geometry(BaseModel):
    """GeoJSON geometry. Point for sightings, Polygon for alert zones."""

    type: str = Field(default="Point")
    coordinates: list[Any] = Field(default_factory=list)

    @field_validator("type")
    @classmethod
    def valid_type(cls, v: str) -> str:
        if v not in {"Point", "Polygon", "LineString"}:
            raise ValueError("unsupported geometry type")
        return v


class RawEvent(BaseModel):
    """Un-normalized output produced by an ingestor."""

    event_type: EventType
    subtype: EventSubtype = EventSubtype.UNKNOWN
    country: Country
    external_id: str = ""
    scope: str = ""
    region: str = ""
    lat: float | None = None
    lon: float | None = None
    geometry: Geometry | None = None
    description: str = ""
    source: str
    source_url: str = ""
    confidence: float = 0.5
    timestamp: datetime | None = None
    raw_text: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("confidence")
    @classmethod
    def clamp_confidence(cls, v: float) -> float:
        return max(0.0, min(1.0, v))


class Event(RawEvent):
    """Normalized, persisted event returned by the API."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    title: str = ""
    status: EventStatus = EventStatus.ACTIVE
    chain_type: str = ""
    opacity: float = 1.0
    expires_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @model_validator(mode="after")
    def validate_geometry_or_coords(self) -> "Event":
        if self.geometry is None and (self.lat is None or self.lon is None):
            raise ValueError("event must have either coordinates or geometry")
        return self

    def is_relevant(self, now: datetime | None = None, include_feed: bool = False) -> bool:
        """True while this event is still current (not cancelled or expired).

        Map snapshots use include_feed=False (only active threat markers and
        state layers). The feed/API uses include_feed=True so informational
        source messages and all-clear wording stay visible in the ledger
        without drawing anything on the map.
        """
        now = now or datetime.now(timezone.utc)
        # Machine dict/JSON reprs are never valid source messages.
        text = (self.raw_text or "").lstrip()
        if text.startswith("{") or "'changed':" in text or '"changed":' in text:
            return False
        timestamp = self.timestamp or self.created_at
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        if now - timestamp > timedelta(hours=24):
            return False
        meta = self.metadata or {}
        if include_feed and (
            meta.get("feed_only")
            or meta.get("informational")
            or meta.get("feed_only_cancel")
            or meta.get("cancellation")
        ):
            return self.status in {EventStatus.ACTIVE, EventStatus.FADED}
        if self.status != EventStatus.ACTIVE:
            return False
        if self.opacity <= 0:
            return False
        if meta.get("cancellation") or meta.get("no_map") or meta.get("informational"):
            return False
        if self.expires_at is not None:
            expires = self.expires_at
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if expires <= now:
                return False
        return True

    @property
    def threat_category(self) -> str:
        """Normalized threat category used for aggregation across sources."""
        if self.metadata.get("cancellation"):
            return "all_clear"
        if self.subtype == EventSubtype.KAB:
            return "cab"
        if self.subtype == EventSubtype.BALLISTIC:
            return "ballistic"
        if self.subtype == EventSubtype.CRUISE_MISSILE:
            return "missile"
        if self.subtype == EventSubtype.ARTILLERY:
            return "artillery"
        if self.subtype == EventSubtype.BALLOON:
            return "balloon"
        if self.event_type == EventType.AIR_DEFENSE:
            return "air_defense"
        if self.event_type == EventType.MISSILE_THREAT:
            # Missile threats without a subtype hint are still missile threats.
            # Previously they fell through to "other", which broke cancellation
            # matching by dedup_key prefix.
            return "missile"
        if self.event_type in {EventType.UAV_SIGHTING, EventType.AIR_RAID_ALERT}:
            return "uav"
        return "other"

    @property
    def dedup_key(self) -> tuple:
        """Category + geozone (+ track id) — the aggregation key from the brief."""
        meta = self.metadata or {}
        if meta.get("map_layer") == "lbs":
            # Each front-line segment is its own geometry, not a repeated
            # report about one event — never merge them by the generic key.
            return ("lbs", self.country.value)
        if meta.get("informational") or meta.get("feed_only"):
            # Every informational/feed-only publication is a distinct source
            # message and must keep its exact original text and timestamp in
            # the feed instead of being merged into a threat chain.
            return ("info", self.country.value, self.id)
        return (
            self.threat_category,
            self.country.value,
            self.region.strip().lower(),
            str(self.metadata.get("district") or self.metadata.get("locality") or "").lower(),
            str(self.metadata.get("track_id") or ""),
        )

    def to_geojson_feature(self) -> dict[str, Any]:
        geom = self.geometry
        if geom is None:
            geom = Geometry(type="Point", coordinates=[self.lon, self.lat])
        return {
            "type": "Feature",
            "id": self.id,
            "geometry": geom.model_dump(),
            "properties": {
                "id": self.id,
                "title": self.title,
                "event_type": self.event_type.value,
                "subtype": self.subtype.value,
                "country": self.country.value,
                "region": self.region,
                "external_id": self.external_id,
                "status": self.status.value,
                "opacity": self.opacity,
                "chain_type": self.chain_type,
                "scope": self.scope,
                "description": self.description,
                "source": self.source,
                "source_url": self.source_url,
                "confidence": self.confidence,
                "timestamp": self.timestamp.isoformat() if self.timestamp else None,
                "raw_text": self.raw_text,
            },
        }


class EventFilters(BaseModel):
    status: EventStatus = EventStatus.ACTIVE
    event_type: EventType | None = None
    subtype: EventSubtype | None = None
    country: Country | None = None
    region: str | None = None
    since: datetime | None = None
    limit: int = Field(default=500, ge=1, le=5000)
    # Live cache/API/WebSocket return only still-relevant events; history is
    # served separately via /api/history.
    include_inactive: bool = False
    # Also include informational feed-only source messages (never drawn on map).
    include_feed: bool = False


class Stats(BaseModel):
    total: int
    last_hour: int
    last_24h: int
    by_type: dict[str, int]
    by_country: dict[str, int]
