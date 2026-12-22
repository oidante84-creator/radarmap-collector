"""Real-time event bus. In-memory by default; Redis Pub/Sub for multi-worker deployments."""

from __future__ import annotations

import hashlib
import json

import asyncio
import json
import logging
from abc import ABC, abstractmethod
from collections import deque
from typing import AsyncIterator

from .config import get_settings
from .schemas import Event
from .timeutil import serialize

logger = logging.getLogger(__name__)
settings = get_settings()


def make_message(event: Event, created: bool = True) -> dict:
    return {
        "action": "create" if created else "update",
        "event": serialize(event),
    }


def make_snapshot(events: list[Event], processing: bool = False, compact: bool = False) -> dict:
    return {
        "action": "snapshot",
        "processing": processing,
        "events": [serialize(event, compact=compact) for event in events],
    }


class Subscription:
    """A single long-lived consumer. Registered at creation so no events are lost."""

    def __init__(self, bus: "EventBus") -> None:
        self._bus = bus
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._open = True
        bus._register(self._queue)

    async def receive(self, timeout: float | None = None) -> dict | None:
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    def close(self) -> None:
        if self._open:
            self._bus._unregister(self._queue)
            self._open = False


class EventBus(ABC):
    @abstractmethod
    async def publish(self, event: Event, created: bool = True) -> None: ...

    async def publish_snapshot(
        self, events: list[Event], processing: bool = False, compact: bool = False,
        force: bool = False,
    ) -> None:
        snapshot = make_snapshot(events, processing, compact=compact)
        payload = json.dumps(snapshot["events"], separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()
        if not force and digest == getattr(self, "_last_snapshot_digest", None):
            return
        self._last_snapshot_digest = digest
        self._last_snapshot_bytes = len(payload)
        await self._broadcast(snapshot)

    @abstractmethod
    async def _broadcast(self, message: dict) -> None: ...

    @abstractmethod
    def _register(self, queue: asyncio.Queue) -> None: ...

    @abstractmethod
    def _unregister(self, queue: asyncio.Queue) -> None: ...

    async def close(self) -> None:
        """Release transport resources on application shutdown."""

    async def prepare(self) -> None:
        """Optional async initialization before a subscription is opened."""

    async def open_subscription(self) -> Subscription:
        await self.prepare()
        return Subscription(self)

    async def subscribe(self) -> AsyncIterator[dict]:
        subscription = await self.open_subscription()
        try:
            while True:
                message = await subscription.receive()
                if message is not None:
                    yield message
        finally:
            subscription.close()


class MemoryEventBus(EventBus):
    def __init__(self, capacity: int = 200) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self._recent: deque[dict] = deque(maxlen=capacity)

    async def publish(self, event: Event, created: bool = True) -> None:
        await self._broadcast(make_message(event, created))

    async def _broadcast(self, message: dict) -> None:
        self._recent.append(message)
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                pass

    def _register(self, queue: asyncio.Queue) -> None:
        self._subscribers.add(queue)

    def _unregister(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)


class RedisEventBus(EventBus):
    """Requires `redis` package and a running Redis (EVENT_BUS=redis)."""

    CHANNEL = "radarmap:events"

    def __init__(self, url: str) -> None:
        from redis import asyncio as aioredis  # type: ignore

        self._redis = aioredis.from_url(url, decode_responses=True)
        self._subscribers: set[asyncio.Queue] = set()
        self._reader_task: asyncio.Task | None = None
        self._ready: asyncio.Event | None = None

    async def prepare(self) -> None:
        if self._reader_task is None:
            self._ready = asyncio.Event()
            self._reader_task = asyncio.create_task(self._read_loop())
        # Do not report the subscription as open until Redis confirms it,
        # otherwise events published in that window would be lost.
        if self._ready is not None:
            await self._ready.wait()

    async def _read_loop(self) -> None:
        while True:
            try:
                pubsub = self._redis.pubsub()
                await pubsub.subscribe(self.CHANNEL)
                if self._ready is not None:
                    self._ready.set()
                async for message in pubsub.listen():
                    if message.get("type") != "message":
                        continue
                    payload = json.loads(message["data"])
                    for queue in list(self._subscribers):
                        try:
                            queue.put_nowait(payload)
                        except asyncio.QueueFull:
                            pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("redis pub/sub reader failed: %s", exc)
                await asyncio.sleep(1)

    async def publish(self, event: Event, created: bool = True) -> None:
        await self._broadcast(make_message(event, created))

    async def _broadcast(self, message: dict) -> None:
        payload = json.dumps(message, ensure_ascii=False)
        await self._redis.publish(self.CHANNEL, payload)

    def _register(self, queue: asyncio.Queue) -> None:
        self._subscribers.add(queue)

    def _unregister(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    async def close(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
            self._reader_task = None
        await self._redis.aclose()


def build_event_bus() -> EventBus:
    if settings.event_bus.lower() == "redis":
        return RedisEventBus(settings.redis_url)
    return MemoryEventBus()


event_bus = build_event_bus()
