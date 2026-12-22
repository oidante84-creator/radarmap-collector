"""Base class for all data adapters (ingestors)."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..state import StateMarker


class Ingestor(ABC):
    """Every ingestor converts one external source into normalized RawEvents."""

    name: str = "base"
    source: str = "base"
    health_url: str = ""

    def __init__(self, interval_seconds: int = 60) -> None:
        self.interval_seconds = interval_seconds
        self.seen_ids: set[str] = set()

    def is_new(self, external_id: str) -> bool:
        """Skip source messages already processed in this run."""
        if not external_id or external_id not in self.seen_ids:
            if external_id:
                self.seen_ids.add(external_id)
            return True
        return False

    @property
    def configured(self) -> bool:
        return True

    @abstractmethod
    async def fetch(self) -> list:
        """Fetch new raw events. Must not raise — log and return [] on error."""
        raise NotImplementedError

    async def fetch_state(self) -> list[StateMarker]:
        """Return the source's currently rendered map zones/markers, if exposed."""
        return []

    async def close(self) -> None:
        """Release any long-lived connection. Override if needed."""

    def describe(self) -> dict:
        from .http import source_health

        return {
            "name": self.name,
            "source": self.source,
            "interval_seconds": self.interval_seconds,
            "configured": self.configured,
            **source_health(self.health_url, self.interval_seconds),
        }
