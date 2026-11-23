"""WebSocket endpoint pushing live events to dashboards.

Protocol (server -> client), one JSON object per frame::

    {"type": "snapshot",     "ts": ..., "data": {...}}   # sent once on connect
    {"type": "telemetry",    "ts": ..., "data": {...}}
    {"type": "device_state", "ts": ..., "data": {...}}
    {"type": "command_acked","ts": ..., "data": {...}}
    {"type": "anomaly",      "ts": ..., "data": {...}}
    ...

The snapshot matters: a dashboard that connects mid-stream would otherwise
show empty cards until the next sensor reading, which at a 30 s telemetry
period is a long blank.

Client -> server is limited to ``{"type": "ping"}``; the socket is an event
feed, not a control channel. Commands go through the REST API so they share
one validation and audit path.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from homepilot_contracts import now_ms

log = logging.getLogger(__name__)
router = APIRouter()

PING_INTERVAL_S = 25.0


@router.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    app = ws.app
    bus = app.state.bus
    registry = app.state.registry
    settings = app.state.settings

    await ws.accept()
    log.info("ws: client connected (total=%d)", bus.subscriber_count + 1)

    try:
        await ws.send_text(
            json.dumps(
                {
                    "type": "snapshot",
                    "ts": now_ms(),
                    "data": {
                        "devices": registry.as_list(),
                        "mock_mode": settings.mock_mode,
                        "mqtt_connected": app.state.mqtt.connected,
                    },
                },
                ensure_ascii=False,
            )
        )
    except Exception:
        log.debug("ws: failed to send snapshot", exc_info=True)
        return

    async with bus.subscribe() as queue:
        reader = asyncio.create_task(_drain_client(ws))
        try:
            while True:
                # Race the next event against the client going away. Waiting on
                # the queue alone would hold this subscriber -- and its queue --
                # for up to one ping interval after a tab closes, because a
                # disconnect is only noticed when the next send fails.
                getter = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait(
                    {getter, reader},
                    timeout=PING_INTERVAL_S,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if reader in done:
                    getter.cancel()
                    break
                if getter not in done:
                    # Idle: keep intermediaries from closing the socket.
                    getter.cancel()
                    await ws.send_text(json.dumps({"type": "ping", "ts": now_ms(), "data": {}}))
                    continue
                event = getter.result()
                await ws.send_text(json.dumps(event.to_dict(), ensure_ascii=False, default=str))
        except (WebSocketDisconnect, RuntimeError):
            pass
        except Exception:
            log.debug("ws: send loop ended", exc_info=True)
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
            log.info("ws: client disconnected")


async def _drain_client(ws: WebSocket) -> None:
    """Consume client frames so a disconnect is noticed promptly."""
    try:
        while True:
            await ws.receive_text()
    except Exception:
        return
