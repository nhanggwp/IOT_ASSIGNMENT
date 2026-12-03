"""T15: the local gateway as a CoreIOT *gateway*, each node a device of its own.

The client speaks the ThingsBoard Gateway MQTT API. Here a real in-process
broker stands in for CoreIOT and a second MQTT client records everything the
gateway sends on ``v1/gateway/#``, so these tests pin the wire format and the
RPC round trip. They do not prove the hosted platform accepts it; that is
checked by hand against the live tenant (docs/COREIOT_SETUP.md).
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any

import paho.mqtt.client as mqtt
import pytest
from conftest import wait_for
from homepilot_contracts import (
    DeviceRole,
    SensorReadings,
    StatusMessage,
    TelemetryMessage,
)
from homepilot_gateway.bus import EventBus
from homepilot_gateway.coreiot.bridge import CoreIotBridge
from homepilot_gateway.coreiot.client import CoreIotClient
from homepilot_gateway.registry import DeviceRegistry
from homepilot_gateway.services.telemetry import COREIOT_DEVICE_TYPE, TelemetryService

pytestmark = pytest.mark.integration


class Recorder:
    """Records every message on v1/gateway/# and can publish as 'the platform'."""

    def __init__(self, host: str, port: int) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="coreiot-stand-in")
        self.client.on_connect = lambda c, *a: (c.subscribe("v1/gateway/#", qos=1), self._ready.set())
        self.client.on_message = self._on_message
        self.client.connect(host, port)
        self.client.loop_start()
        assert self._ready.wait(10)

    def _on_message(self, client, userdata, msg) -> None:
        try:
            payload = json.loads(msg.payload)
        except ValueError:
            payload = {"_raw": msg.payload.decode(errors="replace")}
        with self._lock:
            self.messages.append((msg.topic, payload))

    def on(self, topic: str) -> list[dict[str, Any]]:
        with self._lock:
            return [p for t, p in self.messages if t == topic]

    def close(self) -> None:
        self.client.loop_stop()
        self.client.disconnect()


@pytest.fixture
def anonymous(monkeypatch):
    """The test broker only takes anonymous clients; CoreIOT takes the token as
    the MQTT username. Authentication is not what these tests are about."""
    monkeypatch.setattr(mqtt.Client, "username_pw_set", lambda self, *a, **k: None)


@pytest.fixture
async def gw(mqtt_broker, anonymous):
    rec = Recorder(mqtt_broker.host, mqtt_broker.port)
    client = CoreIotClient(
        host=mqtt_broker.host, port=mqtt_broker.port, access_token="test-token", gateway_mode=True
    )
    assert await client.start(wait_s=10)
    await asyncio.sleep(0.3)  # let the subscription to v1/gateway/rpc land
    yield client, rec
    await client.stop()
    rec.close()


class TestGatewayWireFormat:
    async def test_first_telemetry_announces_the_node_then_sends_its_point(self, gw):
        client, rec = gw
        assert await client.device_telemetry(
            "esp32-sensor-01", "HomePilot sensor node", 1700000000000,
            {"temperature_c": 31.2, "is_anomaly": False},
        )
        await wait_for(lambda: rec.on("v1/gateway/telemetry"), timeout=5)
        assert rec.on("v1/gateway/connect") == [
            {"device": "esp32-sensor-01", "type": "HomePilot sensor node"}
        ]
        assert rec.on("v1/gateway/telemetry") == [
            {"esp32-sensor-01": [
                {"ts": 1700000000000, "values": {"temperature_c": 31.2, "is_anomaly": False}}
            ]}
        ]

    async def test_attributes_and_disconnect(self, gw):
        client, rec = gw
        await client.device_attributes("esp32-controller-01", "HomePilot controller node",
                                       {"fan_state": "on", "firmware": "1.0"})
        await client.device_disconnect("esp32-controller-01")
        await wait_for(lambda: rec.on("v1/gateway/disconnect"), timeout=5)
        assert rec.on("v1/gateway/attributes") == [
            {"esp32-controller-01": {"fan_state": "on", "firmware": "1.0"}}
        ]
        assert rec.on("v1/gateway/disconnect") == [{"device": "esp32-controller-01"}]
        assert client.status()["gateway_devices"] == []

    async def test_rpc_to_a_node_is_routed_by_device_and_answered_with_its_id(self, gw):
        client, rec = gw
        calls: list[tuple[str, str, Any]] = []

        async def handler(device: str, method: str, params: Any) -> dict[str, Any]:
            calls.append((device, method, params))
            return {"success": True, "acknowledged": True}

        client.on_device_rpc = handler
        rec.client.publish("v1/gateway/rpc", json.dumps(
            {"device": "esp32-controller-01", "data": {"id": 7, "method": "setFanState", "params": True}}
        ), qos=1)
        await wait_for(lambda: any("id" in p for p in rec.on("v1/gateway/rpc")), timeout=5)

        assert calls == [("esp32-controller-01", "setFanState", True)]
        replies = [p for p in rec.on("v1/gateway/rpc") if "id" in p]
        assert replies == [
            {"device": "esp32-controller-01", "id": 7, "data": {"success": True, "acknowledged": True}}
        ]
        assert client.status()["gateway_rpc_received"] == 1, "its own echoed reply is not a request"

    async def test_malformed_rpc_is_dropped_without_a_reply(self, gw):
        client, rec = gw
        client.on_device_rpc = lambda *a: (_ for _ in ()).throw(AssertionError("must not run"))
        rec.client.publish("v1/gateway/rpc", b"not json", qos=1)
        rec.client.publish("v1/gateway/rpc", json.dumps({"device": "x", "data": {}}), qos=1)
        await asyncio.sleep(0.5)
        assert [p for p in rec.on("v1/gateway/rpc") if "id" in p] == []


class TestGatewayModeIsOptIn:
    async def test_without_gateway_mode_nothing_goes_to_gateway_topics(self, mqtt_broker, anonymous):
        rec = Recorder(mqtt_broker.host, mqtt_broker.port)
        client = CoreIotClient(host=mqtt_broker.host, port=mqtt_broker.port, access_token="t")
        try:
            assert await client.start(wait_s=10)
            assert not await client.device_connect("a", "b")
            assert not await client.device_telemetry("a", "b", 1, {"x": 1})
            await asyncio.sleep(0.3)
            assert rec.messages == []
        finally:
            await client.stop()
            rec.close()


class TestReconnectReannouncesNodes:
    def test_on_connect_replays_every_known_node(self):
        client = CoreIotClient(access_token="t", gateway_mode=True)
        client._gw_devices = {"esp32-sensor-01": "HomePilot sensor node",
                              "esp32-controller-01": "HomePilot controller node"}

        class FakePaho:
            def __init__(self) -> None:
                self.subscribed: list[str] = []
                self.published: list[tuple[str, dict[str, Any]]] = []

            def subscribe(self, topic, qos=0):
                self.subscribed.append(topic)

            def publish(self, topic, payload, qos=0):
                self.published.append((topic, json.loads(payload)))

        fake = FakePaho()
        client._on_connect(fake, None, None, 0)  # type: ignore[arg-type]
        assert "v1/gateway/rpc" in fake.subscribed
        assert sorted(p["device"] for t, p in fake.published if t == "v1/gateway/connect") == [
            "esp32-controller-01", "esp32-sensor-01"
        ]


# --------------------------------------------------------------------------- #
# The bridge: an RPC addressed to a node acts on that node and no other.
# --------------------------------------------------------------------------- #
@pytest.fixture
def bridge(app):
    return CoreIotBridge(commands=app.state.commands, registry=app.state.registry)


class TestDeviceRpcRouting:
    async def test_fan_rpc_to_the_controller_device_reaches_that_board(self, bridge, virtual_device):
        await wait_for(lambda: bridge._registry.get("esp32-controller-01") is not None, timeout=10)
        out = await bridge.handle_device_rpc("esp32-controller-01", "setFanState", True)
        assert out["success"] and out["acknowledged"], out
        assert virtual_device.fan.state.value == "on"

    async def test_actuator_rpc_to_a_sensor_node_is_refused(self, bridge):
        bridge._registry.apply_telemetry(TelemetryMessage(
            device_id="esp32-sensor-01", readings=SensorReadings(temperature_c=30.0)))
        out = await bridge.handle_device_rpc("esp32-sensor-01", "setFanState", True)
        assert out["success"] is False and "sensor node" in out["error"]
        read = await bridge.handle_device_rpc("esp32-sensor-01", "getTelemetry", None)
        assert read["success"] and read["readings"] == {"temperature_c": 30.0}

    async def test_rpc_to_an_unknown_device_is_refused(self, bridge):
        out = await bridge.handle_device_rpc("not-a-node", "setFanState", True)
        assert out == {"success": False, "error": "unknown device 'not-a-node'"}


# --------------------------------------------------------------------------- #
# The pipeline: what reaches each node's own device.
# --------------------------------------------------------------------------- #
class RecordingSink:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def publish_telemetry(self, *a: Any) -> bool:
        return True

    async def publish_attributes(self, *a: Any) -> bool:
        return True

    async def device_connect(self, *a: Any) -> bool:
        self.calls.append(("connect", a))
        return True

    async def device_disconnect(self, *a: Any) -> bool:
        self.calls.append(("disconnect", a))
        return True

    async def device_telemetry(self, *a: Any) -> bool:
        self.calls.append(("telemetry", a))
        return True

    async def device_attributes(self, *a: Any) -> bool:
        self.calls.append(("attributes", a))
        return True


class _Db:
    async def insert_telemetry(self, *a: Any, **k: Any) -> None: ...
    async def add_event(self, *a: Any, **k: Any) -> None: ...


class _Mqtt:
    def publish(self, *a: Any, **k: Any) -> None: ...


class TestPipelineFeedsNodeDevices:
    def _svc(self, sink: RecordingSink) -> TelemetryService:
        return TelemetryService(registry=DeviceRegistry(), db=_Db(), bus=EventBus(),  # type: ignore[arg-type]
                                mqtt=_Mqtt(), coreiot=sink)  # type: ignore[arg-type]

    async def test_sensor_sample_lands_on_the_sensor_device(self):
        sink = RecordingSink()
        await self._svc(sink).handle_telemetry(TelemetryMessage(
            device_id="esp32-sensor-01", rssi=-50,
            readings=SensorReadings(temperature_c=31.0, motion=False)))
        assert sink.calls == [("telemetry", (
            "esp32-sensor-01", COREIOT_DEVICE_TYPE[DeviceRole.SENSOR_NODE], sink.calls[0][1][2],
            {"temperature_c": 31.0, "motion": False, "rssi": -50},
        ))]

    async def test_presence_connects_and_disconnects_the_node(self):
        sink = RecordingSink()
        svc = self._svc(sink)
        await svc.handle_status(StatusMessage(device_id="esp32-controller-01",
                                              role=DeviceRole.CONTROLLER_NODE, online=True, ip="10.0.0.5"))
        await svc.handle_status(StatusMessage(device_id="esp32-controller-01",
                                              role=DeviceRole.CONTROLLER_NODE, online=False))
        kinds = [(k, a[0]) for k, a in sink.calls]
        assert kinds == [("connect", "esp32-controller-01"), ("attributes", "esp32-controller-01"),
                         ("disconnect", "esp32-controller-01")]
        assert sink.calls[0][1][1] == "HomePilot controller node"
