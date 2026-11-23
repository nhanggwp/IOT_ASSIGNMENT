"""WebSocket event-stream tests.

The dashboard's live view depends on this channel, so what matters is: the
snapshot a client gets on connect, that telemetry arriving over MQTT reaches
subscribers, that an event carries enough to update a tile, and that one slow
client cannot stall the others.

httpx's ASGI transport cannot speak WebSocket, so these run the app behind a
real uvicorn server on a free port with ``lifespan="off"`` -- the ``app``
fixture has already run the lifespan, and running it twice would open a second
MQTT connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import pytest
import uvicorn
import websockets
from conftest import free_port, wait_for

pytestmark = pytest.mark.integration


@pytest.fixture
async def ws_url(app):
    port = free_port()
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started, "uvicorn did not start"

    yield f"ws://127.0.0.1:{port}/ws"

    # force_exit as well: the endpoint parks on queue.get(), so a graceful
    # shutdown waits for a client that is never going to send anything.
    server.should_exit = True
    server.force_exit = True
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
        await asyncio.wait_for(task, timeout=5)


async def recv_until(ws, type_: str, *, timeout: float = 8.0) -> dict:
    """Read frames until one of the wanted type arrives, skipping pings."""
    async with asyncio.timeout(timeout):
        while True:
            frame = json.loads(await ws.recv())
            if frame.get("type") == type_:
                return frame


class TestSnapshot:
    async def test_client_receives_a_snapshot_on_connect(self, ws_url):
        """A dashboard must be able to render immediately, before any event."""
        async with websockets.connect(ws_url) as ws:
            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
            assert frame["type"] == "snapshot"
            assert "devices" in frame["data"]
            assert frame["data"]["mock_mode"] is True
            assert frame["data"]["mqtt_connected"] is True

    async def test_snapshot_includes_a_connected_device(self, ws_url, app, virtual_device):
        await wait_for(
            lambda: app.state.registry.primary_controller() is not None, what="registration"
        )
        async with websockets.connect(ws_url) as ws:
            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
            devices = frame["data"]["devices"]
            assert any(d["device_id"] == virtual_device.device_id for d in devices)

    async def test_snapshot_is_valid_json_with_vietnamese_intact(self, ws_url, app, virtual_device):
        """ensure_ascii=False must not corrupt diacritics on the wire."""
        async with websockets.connect(ws_url) as ws:
            await asyncio.wait_for(ws.recv(), timeout=8)  # snapshot
            await wait_for(
                lambda: app.state.bus.subscriber_count >= 1, what="subscriber registered"
            )
            app.state.bus.emit("note", message="nhiệt độ đã ổn định")
            frame = await recv_until(ws, "note")
            assert frame["data"]["message"] == "nhiệt độ đã ổn định"


class TestTelemetryEvents:
    async def test_mqtt_telemetry_reaches_a_websocket_client(self, ws_url, virtual_device):
        """The whole point of the channel: sensor -> MQTT -> gateway -> browser."""
        async with websockets.connect(ws_url) as ws:
            await asyncio.wait_for(ws.recv(), timeout=8)  # snapshot
            sent = virtual_device.tick()
            assert sent is not None

            frame = await recv_until(ws, "telemetry")
            assert frame["data"]["device_id"] == virtual_device.device_id
            readings = frame["data"]["readings"]
            assert "temperature_c" in readings
            assert readings["temperature_c"] == pytest.approx(
                sent.readings.temperature_c, abs=0.01
            ), "the value shown must be the value the sensor actually published"

    async def test_event_carries_a_timestamp(self, ws_url, virtual_device):
        async with websockets.connect(ws_url) as ws:
            await asyncio.wait_for(ws.recv(), timeout=8)
            virtual_device.tick()
            frame = await recv_until(ws, "telemetry")
            assert isinstance(frame["ts"], int)
            assert frame["ts"] > 1_700_000_000_000, "ts must be epoch milliseconds"

    async def test_state_change_is_broadcast(self, ws_url, app, virtual_device):
        async with websockets.connect(ws_url) as ws:
            await asyncio.wait_for(ws.recv(), timeout=8)
            await app.state.commands.send("set_light", {"state": "on"})
            frame = await recv_until(ws, "device_state")
            assert frame["data"]["device"]["light"]["state"] == "on"
            assert frame["data"]["device_id"]

    async def test_several_clients_all_receive_the_same_event(self, ws_url, virtual_device):
        async with websockets.connect(ws_url) as a, websockets.connect(ws_url) as b:
            await asyncio.wait_for(a.recv(), timeout=8)
            await asyncio.wait_for(b.recv(), timeout=8)
            virtual_device.tick()
            fa = await recv_until(a, "telemetry")
            fb = await recv_until(b, "telemetry")
            assert fa["data"]["device_id"] == fb["data"]["device_id"]


class TestResilience:
    async def test_a_disconnecting_client_does_not_break_the_others(self, ws_url, virtual_device):
        """One closed tab must not take the live dashboard down with it."""
        survivor = await websockets.connect(ws_url)
        try:
            await asyncio.wait_for(survivor.recv(), timeout=8)
            doomed = await websockets.connect(ws_url)
            await asyncio.wait_for(doomed.recv(), timeout=8)
            await doomed.close()
            await asyncio.sleep(0.3)

            virtual_device.tick()
            frame = await recv_until(survivor, "telemetry")
            assert frame["data"]["device_id"] == virtual_device.device_id
        finally:
            await survivor.close()

    async def test_subscriber_count_returns_to_zero(self, ws_url, app):
        """A leaked subscriber queue would grow memory on every page reload."""
        before = app.state.bus.subscriber_count
        async with websockets.connect(ws_url) as ws:
            await asyncio.wait_for(ws.recv(), timeout=8)
            await wait_for(
                lambda: app.state.bus.subscriber_count == before + 1, what="subscriber registered"
            )
        await wait_for(
            lambda: app.state.bus.subscriber_count == before, what="subscriber released"
        )

    async def test_client_text_is_ignored_not_executed(self, ws_url, virtual_device):
        """The socket is read-only; inbound text must never become a command."""
        async with websockets.connect(ws_url) as ws:
            await asyncio.wait_for(ws.recv(), timeout=8)
            await ws.send(json.dumps({"type": "set_light", "params": {"state": "on"}}))
            await ws.send("not even json")
            await asyncio.sleep(0.4)

            assert virtual_device.light.state.value == "off", \
                "a websocket frame must not be able to drive a device"
            virtual_device.tick()
            frame = await recv_until(ws, "telemetry")
            assert frame["data"]["device_id"] == virtual_device.device_id

    async def test_a_slow_consumer_drops_events_instead_of_blocking(self, app):
        """Bounded per-subscriber queues: the oldest event is dropped, nothing stalls."""
        async with app.state.bus.subscribe() as queue:
            for i in range(5000):
                app.state.bus.emit("telemetry", i=i)
            assert queue.qsize() <= queue.maxsize
            first = queue.get_nowait()
            assert first.data["i"] > 0, "the oldest events must be the ones dropped"


class TestAnomalyBroadcast:
    async def test_anomaly_events_reach_the_dashboard(self, ws_url, app):
        async with websockets.connect(ws_url) as ws:
            await asyncio.wait_for(ws.recv(), timeout=8)
            app.state.bus.emit(
                "anomaly",
                device_id="esp32-sensor-01", is_anomaly=True, severity="critical",
                reason="cảm biến đứng yên: 7 mẫu liên tiếp không đổi", score=-0.21,
            )
            frame = await recv_until(ws, "anomaly")
            assert frame["data"]["severity"] == "critical"
            assert "đứng yên" in frame["data"]["reason"]
