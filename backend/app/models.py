"""SQLAlchemy models. Geometry is stored as GeoJSON text to stay DB-agnostic;
in production the same fields map naturally onto PostGIS geography/geometry columns."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, Float, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class EventRow(Base):
    __tablename__ = "events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    chain_type: Mapped[str] = mapped_column(String(64), default="", index=True)
    scope: Mapped[str] = mapped_column(String(16), default="")
    opacity: Mapped[float] = mapped_column(Float, default=1.0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    event_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    subtype: Mapped[str] = mapped_column(String(50), default="unknown")
    country: Mapped[str] = mapped_column(String(8), index=True)
    region: Mapped[str] = mapped_column(String(128), default="")
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    geometry: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    description: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(128))
    source_url: Mapped[str] = mapped_column(String(512), default="")
    confidence: Mapped[float] = mapped_column(Float, default=0.5)
    timestamp: Mapped[datetime] = mapped_column(nullable=False, index=True)
    raw_text: Mapped[str] = mapped_column(Text, default="")
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=_utcnow, onupdate=_utcnow)
    dedup_key: Mapped[str] = mapped_column(String(255), index=True)
    sighting_count: Mapped[int] = mapped_column(Integer, default=1)


class NlpTemplateRow(Base):
    """Reusable classifier result for a slot-normalized message template."""

    __tablename__ = "nlp_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    template_hash: Mapped[str] = mapped_column(String(64), index=True, unique=True)
    pattern: Mapped[str] = mapped_column(Text, default="")
    labels: Mapped[dict] = mapped_column(JSON, default=dict)
    vector: Mapped[list] = mapped_column(JSON, default=list)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    source: Mapped[str] = mapped_column(String(128), default="")
    hits: Mapped[int] = mapped_column(Integer, default=1)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=_utcnow, onupdate=_utcnow)


class EventMessageRow(Base):
    """One raw source report in a chain — keeps sources separated and sortable."""

    __tablename__ = "event_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(36), index=True)
    source: Mapped[str] = mapped_column(String(128), index=True)
    external_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    # Hash of (event_id + source report identity); unique across ingestor processes.
    message_key: Mapped[str] = mapped_column(String(64), default="", index=True)
    timestamp: Mapped[datetime] = mapped_column(index=True)
    received_at: Mapped[datetime] = mapped_column(default=_utcnow)
    phase: Mapped[str] = mapped_column(String(16), default="start")
    raw_text: Mapped[str] = mapped_column(Text, default="")
    country: Mapped[str] = mapped_column(String(8), default="")
    region: Mapped[str] = mapped_column(String(128), default="")
    chain_type: Mapped[str] = mapped_column(String(64), default="")
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)

    __table_args__ = (
        Index("ix_event_messages_source_ext", "source", "external_id"),
    )


class StateRow(Base):
    """Latest rendered map state reported by a source."""

    __tablename__ = "state_rows"

    source: Mapped[str] = mapped_column(String(128), primary_key=True)
    geo_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    threat: Mapped[str] = mapped_column(String(32), default="uav")
    scope: Mapped[str] = mapped_column(String(16), default="oblast")
    region: Mapped[str] = mapped_column(String(128), default="")
    district: Mapped[str] = mapped_column(String(128), default="")
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, default=0.7)
    label: Mapped[str] = mapped_column(String(255), default="")
    fade_ttl: Mapped[float] = mapped_column(Float, default=0.0)
    fade_tau: Mapped[float] = mapped_column(Float, default=0.0)
    base_opacity: Mapped[float] = mapped_column(Float, default=1.0)
    stamp: Mapped[datetime] = mapped_column(default=_utcnow)


class StateSourceRow(Base):
    __tablename__ = "state_sources"

    source: Mapped[str] = mapped_column(String(128), primary_key=True)
    last_poll: Mapped[datetime] = mapped_column(default=_utcnow)
    markers: Mapped[int] = mapped_column(Integer, default=0)
    cleared: Mapped[list] = mapped_column(JSON, default=list)
