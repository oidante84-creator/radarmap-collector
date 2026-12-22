"""Application settings, loaded from environment variables / .env file."""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Radar Map — объединённая карта событий"

    # Storage. SQLite by default; PostgreSQL/PostGIS via DATABASE_URL in production.
    database_url: str = "sqlite:///./data/events.db"

    # Real-time: "memory" or "redis" (both need no credentials).
    event_bus: str = "memory"
    redis_url: str = "redis://localhost:6379/0"

    # Deduplication of reports about the same incident.
    dedup_window_seconds: int = 900
    dedup_distance_km: float = 10.0

    # Safety net: an event older than this (MSK wall-clock) is no longer shown
    # even if no all-clear message arrived. Fixations/PVO fade after 30 minutes.
    max_active_age_hours: float = 24.0

    # Optional AmneziaWG/SOCKS5 fallback for sources unreachable directly.
    vpn_enabled: bool = False
    vpn_socks_url: str = "socks5://127.0.0.1:25344"

    # alerts.in.ua blocks our networks with Cloudflare (403) even through VPN.
    alerts_in_ua_llm_enabled: bool = False

    # Read-only GitHub-published snapshot URL; when set, local ingestors are
    # replaced by a single gzip download per minute.
    cloud_url: str = ""

    cors_origins: str = "*"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
