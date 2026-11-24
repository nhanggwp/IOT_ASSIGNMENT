"""MQTT bridge between the broker (a background thread) and the asyncio app.

``paho-mqtt`` runs its network loop on its own thread. Every callback below
therefore does the minimum amount of work and hands the payload to the event
loop with ``call_soon_threadsafe`` -- touching asyncio objects directly from
the paho thread is a race.

The bridge owns no business logic: it decodes a payload into a contract model
and calls the handler the application registered. That keeps the transport
testable (``tests/test_mqtt_contract.py`` drives handlers without a broker).
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
from uuid import uuid4
from collections.abc import Awaitable, Callable
from typing import Any

import paho.mqtt.client as mqtt
from homepilot_contracts import (
    AckMessage,
    ContractError,
    DeviceStateMessage,
    StatusMessage,
    TelemetryMessage,
    encode,
    now_ms,
    topics,
)
from pydantic import BaseModel

log = logging.getLogger(__name__)

Handler = Callable[[Any], Awaitable[None]]


class MqttBridge:
    """Thread-safe MQTT client that dispatches typed messages to async handlers."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        client_id: str = "homepilot-gateway",
        username: str = "",
        password: str = "",
        keepalive: int = 30,
        use_tls: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.client_id = client_id
        # An MQTT client id names a *session*, not a device. Two gateways
        # started against one broker with the same id evict each other in a
        # loop: every eviction fires the other's will, so devices flap offline
        # and commands time out, and nothing in either log names the cause --
        # each process only sees its own reconnects. The published identity
        # stays `client_id`; only the session id is made unique, once per
        # process so a reconnect resumes rather than displaces itself.
        self.session_id = f"{client_id}-{uuid4().hex[:8]}"
        self.keepalive = keepalive

        self._loop: asyncio.AbstractEventLoop | None = None
        self._connected = threading.Event()
        #: Handler tasks scheduled from the paho thread, so stop() can drain them.
        self._inflight: set[asyncio.Task[Any]] = set()
        self._ever_connected = False
        self._connect_attempts = 0
        self._last_error: str | None = None
        self._rx_count = 0
        self._tx_count = 0
        self._decode_errors = 0

        self.on_telemetry: Handler | None = None
        self.on_state: Handler | None = None
        self.on_ack: Handler | None = None
        self.on_status: Handler | None = None
        self.on_connection_change: Callable[[bool], Awaitable[None]] | None = None

        self._client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=self.session_id,
            protocol=mqtt.MQTTv311,
            clean_session=True,
        )
        if username:
            self._client.username_pw_set(username, password or None)
        if use_tls:
            self._client.tls_set()

        # Publish a retained "gateway offline" LWT so dashboards and CoreIOT
        # can tell a crash apart from a quiet system.
        self._client.will_set(
            topics.GATEWAY_STATUS,
            encode(StatusMessage(device_id=client_id, online=False, reason="lwt")),
            qos=1,
            retain=True,
        )
        self._client.reconnect_delay_set(min_delay=1, max_delay=30)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

    # --------------------------------------------------------------- status --
    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def stats(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "host": self.host,
            "port": self.port,
            "client_id": self.client_id,
            "session_id": self.session_id,
            "ever_connected": self._ever_connected,
            "connect_attempts": self._connect_attempts,
            "last_error": self._last_error,
            "messages_received": self._rx_count,
            "messages_published": self._tx_count,
            "decode_errors": self._decode_errors,
        }

    # ------------------------------------------------------------ lifecycle --
    async def start(self, *, wait_s: float = 5.0) -> bool:
        """Start the network loop and wait briefly for the first CONNACK.

        Returns ``True`` if connected within ``wait_s``. A ``False`` return is
        not fatal: paho keeps retrying in the background and the gateway
        reports ``mqtt.connected=false`` on ``/api/system/health`` meanwhile.
        """
        self._loop = asyncio.get_running_loop()
        self._connect_attempts += 1
        try:
            self._client.connect_async(self.host, self.port, self.keepalive)
            self._client.loop_start()
        except (OSError, socket.gaierror) as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            log.error("mqtt: initial connect failed: %s", self._last_error)
            return False

        try:
            await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(None, self._connected.wait, wait_s),
                timeout=wait_s + 1,
            )
        except TimeoutError:
            pass
        if not self.connected:
            log.warning(
                "mqtt: not connected to %s:%s after %.1fs -- retrying in background",
                self.host, self.port, wait_s,
            )
        return self.connected

    async def stop(self) -> None:
        """Publish a graceful offline status, then disconnect."""
        try:
            if self.connected:
                self.publish(
                    topics.GATEWAY_STATUS,
                    StatusMessage(device_id=self.client_id, online=False, reason="shutdown"),
                    retain=True,
                )
        except Exception:  # pragma: no cover - best effort on shutdown
            log.debug("mqtt: could not publish shutdown status", exc_info=True)
        self._client.loop_stop()
        self._client.disconnect()
        self._connected.clear()
        await self._drain()

    async def _drain(self, timeout: float = 2.0) -> None:
        """Wait for handler tasks already scheduled to finish.

        Disconnecting makes paho deliver whatever it had buffered (and a late
        LWT from a peer can arrive in the same breath), each of which schedules
        a handler task. Those tasks write to SQLite, so returning from stop()
        while they are still pending means they run against a database the
        caller has since closed -- which showed up as "Cannot operate on a
        closed database" during shutdown. Yield first so any
        call_soon_threadsafe callback still queued gets to create its task.
        """
        for _ in range(3):
            await asyncio.sleep(0)
            if not self._inflight:
                continue
            done, pending = await asyncio.wait(set(self._inflight), timeout=timeout)
            if pending:
                log.warning("mqtt: %d handler task(s) did not finish in time", len(pending))
                for task in pending:
                    task.cancel()
                return

    # -------------------------------------------------------------- publish --
    def publish(
        self, topic: str, message: BaseModel | bytes | str, *, qos: int = 1, retain: bool | None = None
    ) -> bool:
        """Publish a contract model (or raw payload). Returns False if not connected."""
        payload = encode(message) if isinstance(message, BaseModel) else message
        if retain is None:
            retain = topics.should_retain(topic)
        info = self._client.publish(topic, payload, qos=qos, retain=retain)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            log.warning("mqtt: publish to %s failed rc=%s", topic, info.rc)
            return False
        self._tx_count += 1
        log.debug("mqtt -> %s (%d bytes, qos=%d, retain=%s)", topic, len(payload), qos, retain)
        return True

    # ------------------------------------------------------ paho callbacks --
    def _on_connect(self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        if getattr(reason_code, "is_failure", False) or (isinstance(reason_code, int) and reason_code != 0):
            self._last_error = f"connack: {reason_code}"
            log.error("mqtt: connection refused (%s)", reason_code)
            return
        self._connected.set()
        self._ever_connected = True
        self._last_error = None
        log.info("mqtt: connected to %s:%s as %s", self.host, self.port, self.client_id)
        for topic, qos in topics.GATEWAY_SUBSCRIPTIONS:
            client.subscribe(topic, qos=qos)
        log.info("mqtt: subscribed to %d topic filters", len(topics.GATEWAY_SUBSCRIPTIONS))
        client.publish(
            topics.GATEWAY_STATUS,
            encode(StatusMessage(device_id=self.client_id, online=True)),
            qos=1, retain=True,
        )
        self._notify_connection(True)

    def _on_disconnect(self, client: mqtt.Client, userdata: Any, *args: Any) -> None:
        reason = args[1] if len(args) > 1 else (args[0] if args else "unknown")
        was = self._connected.is_set()
        self._connected.clear()
        self._last_error = f"disconnected: {reason}"
        if was:
            log.warning("mqtt: disconnected (%s) -- paho will retry", reason)
            self._notify_connection(False)

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        self._rx_count += 1
        topic = msg.topic
        try:
            if topic.endswith("/telemetry"):
                self._dispatch(self.on_telemetry, TelemetryMessage, msg.payload, topic)
            elif topic.endswith("/state"):
                self._dispatch(self.on_state, DeviceStateMessage, msg.payload, topic)
            elif topic.endswith("/ack"):
                self._dispatch(self.on_ack, AckMessage, msg.payload, topic)
            elif topic.endswith("/status"):
                self._dispatch(self.on_status, StatusMessage, msg.payload, topic)
            else:
                log.debug("mqtt: ignoring unrouted topic %s", topic)
        except Exception:  # pragma: no cover - never let the paho thread die
            log.exception("mqtt: unhandled error routing %s", topic)

    # --------------------------------------------------------------- plumbing --
    def _dispatch(self, handler: Handler | None, model: type[BaseModel], payload: bytes, topic: str) -> None:
        if handler is None:
            return
        try:
            parsed = model.model_validate_json(payload)
        except Exception as exc:
            self._decode_errors += 1
            log.warning("mqtt: dropping malformed payload on %s: %s", topic, ContractError(str(exc)))
            return
        # Unsynchronised ESP32 clocks send millis() since boot. Use reception
        # time for storage, chart windows and presence until they have UTC.
        if getattr(parsed, "mode", None) == "real" and parsed.ts < 1_000_000_000_000:
            parsed = parsed.model_copy(update={"ts": now_ms()})
        self._run_async(handler(parsed))

    def _run_async(self, coro: Awaitable[None]) -> None:
        """Schedule a coroutine on the app's event loop from the paho thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            log.debug("mqtt: event loop unavailable, dropping message")
            return
        def _schedule() -> None:
            # Runs on the event loop, so mutating _inflight here is safe even
            # though the call originates on the paho thread.
            task = loop.create_task(coro)  # type: ignore[arg-type]
            self._inflight.add(task)
            task.add_done_callback(self._inflight.discard)
            task.add_done_callback(self._log_task_error)
        loop.call_soon_threadsafe(_schedule)

    @staticmethod
    def _log_task_error(task: asyncio.Task[Any]) -> None:
        if not task.cancelled() and task.exception() is not None:
            log.error("mqtt handler raised", exc_info=task.exception())

    def _notify_connection(self, connected: bool) -> None:
        if self.on_connection_change is not None:
            self._run_async(self.on_connection_change(connected))
