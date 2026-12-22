"""Processing state shared by the ingestor manager and the API/UI."""

from __future__ import annotations

from datetime import datetime, timezone


class ProcessingState:
    def __init__(self) -> None:
        self.active = 0
        self.started_at: datetime | None = None
        self.last_completed_at: datetime | None = None
        self.processed_total = 0
        self.bootstrapping = True

    def enter(self) -> None:
        if self.active == 0:
            self.started_at = datetime.now(timezone.utc)
        self.active += 1

    def exit(self, processed: int = 0) -> None:
        self.active = max(0, self.active - 1)
        self.processed_total += processed
        if self.active == 0:
            self.last_completed_at = datetime.now(timezone.utc)

    def finish_bootstrap(self) -> None:
        self.bootstrapping = False

    def to_dict(self) -> dict:
        stalled = (
            self.active > 0
            and self.last_completed_at is not None
            and (datetime.now(timezone.utc) - self.last_completed_at).total_seconds() > 60
        )
        return {
            "processing": self.bootstrapping or stalled,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "last_completed_at": (
                self.last_completed_at.isoformat() if self.last_completed_at else None
            ),
            "processed_total": self.processed_total,
        }


processing_state = ProcessingState()
