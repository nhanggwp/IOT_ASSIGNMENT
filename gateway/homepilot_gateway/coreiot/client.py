"""CoreIOT (ThingsBoard-compatible) MQTT bridge.

CoreIOT follows the ThingsBoard device API, so the gateway appears as **one
device** whose access token is the MQTT username:

===========================  =========================================
``v1/devices/me/telemetry``  gateway -> CoreIOT, sensor values
``v1/devices/me/attributes`` gateway -> CoreIOT, device attributes
``v1/devices/me/rpc/request/+``   CoreIOT -> gateway, an RPC call
``v1/devices/me/rpc/response/$id`` gateway -> CoreIOT, the RPC result
===========================  =========================================

**This code has not been run against a live CoreIOT tenant.** It is written to
the documented ThingsBoard device API and exercised against a local broker in
``tests/test_coreiot_bridge.py``, which proves the payload shapes and the RPC
round-trip but *not* that the hosted platform accepts them. ``is_verified``
stays False until a real connection succeeds, and the gateway reports that
state rather than implying integration. See ``docs/COREIOT_SETUP.md``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from uuid import uuid4
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import paho.mqtt.client as mqtt
from homepilot_contracts import SensorReadings

log = logging.getLogger("homepilot.coreiot")

TELEMETRY_TOPIC = "v1/devices/me/telemetry"
ATTRIBUTES_TOPIC = "v1/devices/me/attributes"
RPC_REQUEST_SUB = "v1/devices/me/rpc/request/+"
RPC_RESPONSE_FMT = "v1/devices/me/rpc/response/{request_id}"
ATTRIBUTES_REQUEST = "v1/devices/me/attributes/request/{request_id}"

_RPC_ID_RE = re.compile(r"/rpc/request/(\d+)$")

RpcHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def telemetry_payload(readings: SensorReadings) -> dict[str, Any]:
    """The ``values`` object of a ThingsBoard telemetry message.

    ThingsBoard stores one row per scalar key, so every value must be a
    number, string or boolean -- a nested object would be rejected or stored
    as an opaque string. Missing metrics are omitted rather than sent as null,
    so a half-broken sensor does not overwrite good history with blanks.
    """
    return readings.model_dump(mode="json", exclude_none=True)


@dataclass
class CoreIotClient:
    """One MQTT connection to CoreIOT, using the device access token."""

    host: str = "app.coreiot.io"
    port: int = 1883
    access_token: str = ""
    device_name: str = "HomePilot-Gateway"
    client_id: str = "homepilot-coreiot-bridge"
    #: Session id actually sent to CoreIOT. Unique per process: CoreIOT, like
    #: any MQTT broker, lets a second connection with the same client id evict
    #: the first, and two gateways left running against one device token then
    #: take turns being kicked. The visible symptom is a dashboard switch
    #: failing with "Request timeout" while both gateways report themselves
    #: healthy, because the RPC is routed to whichever session just died.
    keepalive: int = 60

    on_rpc: RpcHandler | None = None

    _client: mqtt.Client | None = field(default=None, init=False, repr=False)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)
    _connected: threading.Event = field(default_factory=threading.Event, init=False)
    _telemetry_sent: int = field(default=0, init=False)
    _rpc_received: int = field(default=0, init=False)
    _last_error: str | None = field(default=None, init=False)
    _ever_connected: bool = field(default=False, init=False)
    session_id: str = field(
        default_factory=lambda: f"homepilot-coreiot-bridge-{uuid4().hex[:8]}", init=False
    )

    # --------------------------------------------------------------- state --
    @property
    def configured(self) -> bool:
        return bool(self.access_token.strip())

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    @property
    def is_verified(self) -> bool:
        """True only once a real CoreIOT broker has accepted this connection."""
        return self._ever_connected

    def status(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "connected": self.connected,
            "verified_against_live_platform": self.is_verified,
            "host": self.host,
            "port": self.port,
            "device_name": self.device_name,
            "telemetry_sent": self._telemetry_sent,
            "rpc_received": self._rpc_received,
            "session_id": self.session_id,
            "last_error": self._last_error,
            "note": (
                None
                if self._ever_connected
                else "No successful CoreIOT connection yet; see docs/COREIOT_SETUP.md"
            ),
        }

    # ----------------------------------------------------------- lifecycle --
    async def start(self, *, wait_s: float = 5.0) -> bool:
        if not self.configured:
            self._last_error = "COREIOT_ACCESS_TOKEN is empty"
            log.info("coreiot: no access token configured -- bridge disabled")
            return False

        self._loop = asyncio.get_running_loop()
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.session_id)
        # ThingsBoard device auth: the access token is the MQTT username.
        client.username_pw_set(self.access_token)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(min_delay=2, max_delay=60)
        self._client = client

        try:
            client.connect_async(self.host, self.port, self.keepalive)
            client.loop_start()
        except OSError as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            log.error("coreiot: connect failed: %s", self._last_error)
            return False

        await asyncio.get_running_loop().run_in_executor(None, self._connected.wait, wait_s)
        if not self.connected:
            log.warning(
                "coreiot: not connected to %s:%s after %.1fs -- telemetry will be dropped "
                "until the link comes up",
                self.host, self.port, wait_s,
            )
        return self.connected

    async def stop(self) -> None:
        if self._client is not None:
            self._client.loop_stop()
            self._client.disconnect()
        self._connected.clear()

    # ------------------------------------------------------------ publish --
    async def publish_telemetry(self, readings: SensorReadings, ts: int) -> bool:
        """Send one telemetry point. ThingsBoard accepts {"ts":..,"values":{..}}."""
        values = telemetry_payload(readings)
        if not values:
            return False
        return self._publish(TELEMETRY_TOPIC, {"ts": ts, "values": values})

    async def publish_attributes(self, attrs: dict[str, Any]) -> bool:
        return self._publish(ATTRIBUTES_TOPIC, attrs)

    async def publish_anomaly(self, event: dict[str, Any]) -> bool:
        """Send one detector verdict as telemetry keys on the gateway device.

        ``is_anomaly`` and ``anomaly_score`` go up on every sample so CoreIOT
        can chart the score and a RuleChain can alarm on the flag; the reason
        and severity only accompany a positive verdict.
        """
        values: dict[str, Any] = {
            "is_anomaly": bool(event.get("is_anomaly")),
            "anomaly_score": round(float(event.get("score", 0.0)), 5),
        }
        if values["is_anomaly"]:
            values["anomaly_reason"] = str(event.get("reason", ""))[:255]
            values["anomaly_severity"] = event.get("severity", "warning")
        payload: dict[str, Any] = {"values": values}
        if event.get("ts") is not None:
            payload["ts"] = int(event["ts"])
        return self._publish(TELEMETRY_TOPIC, payload)

    def _publish(self, topic: str, payload: dict[str, Any]) -> bool:
        if self._client is None or not self.connected:
            return False
        info = self._client.publish(topic, json.dumps(payload, ensure_ascii=False), qos=1)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            log.debug("coreiot: publish to %s failed rc=%s", topic, info.rc)
            return False
        if topic == TELEMETRY_TOPIC:
            self._telemetry_sent += 1
        return True

    # ---------------------------------------------------------- callbacks --
    def _on_connect(self, client: mqtt.Client, userdata: Any, flags: Any, rc: Any, props: Any = None) -> None:
        if getattr(rc, "is_failure", False) or (isinstance(rc, int) and rc != 0):
            self._last_error = (
                f"CoreIOT refused the connection ({rc}). "
                "A bad access token usually shows up as 'Not authorized'."
            )
            log.error("coreiot: %s", self._last_error)
            return
        self._connected.set()
        self._ever_connected = True
        self._last_error = None
        log.info("coreiot: connected to %s:%s as %s", self.host, self.port, self.device_name)
        client.subscribe(RPC_REQUEST_SUB, qos=1)

    def _on_disconnect(self, client: mqtt.Client, userdata: Any, *args: Any) -> None:
        if self._connected.is_set():
            log.warning("coreiot: disconnected -- will retry")
        self._connected.clear()

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        match = _RPC_ID_RE.search(msg.topic)
        if not match:
            return
        request_id = match.group(1)
        self._rpc_received += 1
        try:
            body = json.loads(msg.payload)
        except ValueError:
            log.warning("coreiot: RPC %s had a non-JSON body", request_id)
            self._respond(request_id, {"success": False, "error": "invalid JSON"})
            return

        log.info("coreiot: RPC %s -> %s", request_id, body.get("method"))
        if self.on_rpc is None or self._loop is None:
            self._respond(request_id, {"success": False, "error": "no RPC handler registered"})
            return

        async def _run() -> None:
            try:
                result = await self.on_rpc(body.get("method", ""), body.get("params") or {})  # type: ignore[misc]
            except Exception as exc:
                log.exception("coreiot: RPC handler failed")
                result = {"success": False, "error": str(exc)}
            self._respond(request_id, result)

        self._loop.call_soon_threadsafe(lambda: self._loop.create_task(_run()))  # type: ignore[union-attr]

    def _respond(self, request_id: str, payload: dict[str, Any]) -> None:
        if self._client is None:
            return
        self._client.publish(
            RPC_RESPONSE_FMT.format(request_id=request_id),
            json.dumps(payload, ensure_ascii=False),
            qos=1,
        )
