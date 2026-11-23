"""In-process publish/subscribe fan-out between MQTT ingest and WebSocket clients.

The MQTT thread hands messages to the event loop, the loop fans them out to
every connected dashboard. Subscribers get their own bounded queue so a slow
or wedged browser tab can never block ingest -- it just loses its oldest
frames, which for a live dashboard is the right trade.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from homepilot_contracts import now_ms

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Event:
    """One message pushed to dashboards over the WebSocket."""

    type: str
    data: dict[str, Any] = field(default_factory=dict)
    ts: int = field(default_factory=now_ms)

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "ts": self.ts, "data": self.data}


class EventBus:
    """Async fan-out with per-subscriber bounded queues."""

    def __init__(self, queue_size: int = 256) -> None:
        self._subscribers: set[asyncio.Queue[Event]] = set()
        self._queue_size = queue_size
        self._dropped = 0

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def dropped_count(self) -> int:
        """Frames discarded because a subscriber's queue was full."""
        return self._dropped

    def publish(self, event: Event) -> None:
        """Fan ``event`` out. Safe to call from the event loop thread."""
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                # Drop the oldest frame and retry once: a dashboard is better
                # served by the newest state than by a stalled backlog.
                self._dropped += 1
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(event)

    def emit(self, type_: str, **data: Any) -> None:
        """Convenience wrapper: ``bus.emit("telemetry", temperature_c=30.1)``."""
        self.publish(Event(type=type_, data=data))

    @contextlib.asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[Event]]:
        """Context-managed subscription; the queue is removed on exit."""
        q: asyncio.Queue[Event] = asyncio.Queue(maxsize=self._queue_size)
        self._subscribers.add(q)
        log.debug("bus subscriber added (total=%d)", len(self._subscribers))
        try:
            yield q
        finally:
            self._subscribers.discard(q)
            log.debug("bus subscriber removed (total=%d)", len(self._subscribers))

    async def stream(self) -> AsyncIterator[Event]:
        """Yield events for one subscriber until the consumer stops iterating."""
        async with self.subscribe() as q:
            while True:
                yield await q.get()
