"""Virtual ESP32: a real MQTT client that behaves exactly like the firmware.

This is **not** a backend mock. It opens its own TCP connection to the same
broker, registers the same Last-Will-and-Testament, subscribes to the same
command topics and publishes the same retained state -- so the gateway cannot
distinguish it from the controller node, and nothing in the gateway has a
"simulation" code path. Swapping to real hardware means stopping this process.

The behaviours below mirror ``firmware/controller_node`` one for one:

* command de-duplication over a bounded ring of recent ``command_id``s,
* rejection of expired commands,
* ack *then* retained state, in that order, so an observer never sees an ack
  referring to a state it has not been told about,
* a monotonic ``seq`` per publish.
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import paho.mqtt.client as mqtt
from homepilot_contracts import (
    AckMessage,
    AckStatus,
    CommandAction,
    CommandDeduper,
    CommandMessage,
    DeviceRole,
    DeviceStateMessage,
    FanState,
    LcdState,
    LightState,
    PowerState,
    RGB,
    RunMode,
    SensorHealth,
    SensorReadings,
    StatusMessage,
    TelemetryMessage,
    encode,
    now_ms,
    topics,
)

from .sensors import FaultInjector, RoomModel

log = logging.getLogger("homepilot.sim")

FIRMWARE_VERSION = "sim-0.3.0"


@dataclass
class VirtualESP32:
    """A simulated controller node speaking the production MQTT contract."""

    device_id: str = "esp32-controller-01"
    mqtt_host: str = "localhost"
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""
    telemetry_interval_s: float = 5.0
    seed: int | None = None

    #: Probability per telemetry tick of a brief, self-healing disconnect.
    #: Exercises the gateway's LWT handling and the dashboard's offline badge.
    disconnect_probability: float = 0.0
    disconnect_duration_s: float = 6.0

    #: Probability per tick that one sensor reports a fault for a single sample.
    sensor_fault_probability: float = 0.0

    room: RoomModel = field(default_factory=RoomModel)
    faults: FaultInjector = field(default_factory=FaultInjector)

    light: LightState = field(default_factory=LightState)
    fan: FanState = field(default_factory=FanState)
    lcd: LcdState = field(default_factory=LcdState)

    _client: mqtt.Client = field(init=False, repr=False)
    _dedup: CommandDeduper = field(default_factory=lambda: CommandDeduper(capacity=64), init=False)
    _seq: int = field(default=0, init=False)
    _started_at: float = field(default_factory=time.monotonic, init=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False)
    _rng: random.Random = field(init=False, repr=False)
    _connected: threading.Event = field(default_factory=threading.Event, init=False)
    _last_command_id: str | None = field(default=None, init=False)
    _health: dict[str, SensorHealth] = field(default_factory=dict, init=False)

    telemetry_sent: int = field(default=0, init=False)
    commands_handled: int = field(default=0, init=False)
    duplicates_rejected: int = field(default=0, init=False)

    # --------------------------------------------------------------- setup --
    def __post_init__(self) -> None:
        self._rng = random.Random(self.seed)
        if self.room.seed is None and self.seed is not None:
            self.room = RoomModel(seed=self.seed)
        self._client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"sim-{self.device_id}",
            protocol=mqtt.MQTTv311,
        )
        if self.mqtt_username:
            self._client.username_pw_set(self.mqtt_username, self.mqtt_password or None)
        self._client.will_set(
            topics.status_topic(self.device_id),
            encode(self._status(online=False, reason="lwt")),
            qos=1, retain=True,
        )
        self._client.reconnect_delay_set(min_delay=1, max_delay=10)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

    # ------------------------------------------------------------ lifecycle --
    def connect(self, timeout_s: float = 10.0) -> bool:
        log.info("sim %s: connecting to %s:%s", self.device_id, self.mqtt_host, self.mqtt_port)
        self._client.connect(self.mqtt_host, self.mqtt_port, keepalive=30)
        self._client.loop_start()
        return self._connected.wait(timeout_s)

    def disconnect(self, *, graceful: bool = True) -> None:
        if graceful and self._client.is_connected():
            self._publish(
                topics.status_topic(self.device_id),
                self._status(online=False, reason="shutdown"),
                retain=True,
            )
            time.sleep(0.05)
        self._client.loop_stop()
        self._client.disconnect()
        self._connected.clear()

    def stop(self) -> None:
        self._stop.set()

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    # ----------------------------------------------------------- main loop --
    def run_forever(self) -> None:
        """Publish telemetry on an interval until :meth:`stop` is called."""
        log.info("sim %s: telemetry every %.1fs", self.device_id, self.telemetry_interval_s)
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("sim %s: tick failed", self.device_id)
            self._stop.wait(self.telemetry_interval_s)
        self.disconnect()
        log.info(
            "sim %s: stopped (telemetry=%d commands=%d duplicates=%d)",
            self.device_id, self.telemetry_sent, self.commands_handled, self.duplicates_rejected,
        )

    def tick(self) -> TelemetryMessage | None:
        """One telemetry period: maybe drop the link, sample sensors, publish."""
        if self.disconnect_probability and self._rng.random() < self.disconnect_probability:
            self._simulate_dropout()
            return None
        msg = self.build_telemetry()
        self._publish(topics.telemetry_topic(self.device_id), msg)
        self.telemetry_sent += 1
        return msg

    def build_telemetry(self) -> TelemetryMessage:
        """Sample the room model, apply faults, and wrap it in the contract type."""
        raw = self.room.step(
            fan_on=self.fan.state is PowerState.ON,
            fan_speed=self.fan.speed,
            led_on=self.light.state is PowerState.ON,
            led_brightness=self.light.brightness,
        )
        reading = self.faults.apply(raw)
        self._health = {
            "dht20": SensorHealth.OK,
            "light": SensorHealth.OK,
            "pir": SensorHealth.OK,
        }

        # A transient single-sample fault: the DHT20's CRC fails and the node
        # reports no temperature/humidity rather than inventing a value.
        if self.sensor_fault_probability and self._rng.random() < self.sensor_fault_probability:
            self._health["dht20"] = SensorHealth.FAULT
            reading = dict(reading)
            reading["temperature_c"] = None  # type: ignore[assignment]
            reading["humidity_pct"] = None  # type: ignore[assignment]
            log.debug("sim %s: injected DHT20 read failure", self.device_id)
        if self.faults.stuck:
            self._health["dht20"] = SensorHealth.STALE
        if self.faults.dropout:
            self._health["dht20"] = SensorHealth.FAULT
            self._health["light"] = SensorHealth.FAULT

        self._seq += 1
        return TelemetryMessage(
            device_id=self.device_id,
            seq=self._seq,
            role=DeviceRole.VIRTUAL,
            mode=RunMode.MOCK,
            readings=SensorReadings(
                temperature_c=reading.get("temperature_c"),
                humidity_pct=reading.get("humidity_pct"),
                light_raw=reading.get("light_raw"),
                light_lux_est=reading.get("light_lux_est"),
                motion=reading.get("motion"),
            ),
            health=self._health,
            rssi=self._rng.randint(-72, -45),
            uptime_s=int(time.monotonic() - self._started_at),
        )

    # ------------------------------------------------------------ commands --
    def handle_command(self, cmd: CommandMessage) -> AckMessage:
        """Apply one command with the same guards as the firmware."""
        received = now_ms()

        if cmd.device_id != self.device_id:
            # Targeted at another node; the broadcast topic delivers to everyone.
            return AckMessage(
                device_id=self.device_id, command_id=cmd.command_id,
                status=AckStatus.REJECTED, error=f"not for this device ({cmd.device_id})",
            )

        if self._dedup.seen(cmd.command_id):
            self.duplicates_rejected += 1
            log.info("sim %s: duplicate command %s ignored", self.device_id, cmd.command_id[:8])
            return AckMessage(
                device_id=self.device_id, command_id=cmd.command_id, status=AckStatus.DUPLICATE,
            )

        if cmd.is_expired(received):
            return AckMessage(
                device_id=self.device_id, command_id=cmd.command_id,
                status=AckStatus.REJECTED,
                error=f"command expired at {cmd.expires_at}, now {received}",
            )

        try:
            params = cmd.typed_params()
        except Exception as exc:
            return AckMessage(
                device_id=self.device_id, command_id=cmd.command_id,
                status=AckStatus.REJECTED, error=f"invalid params: {str(exc).splitlines()[0]}",
            )

        try:
            self._apply(cmd.action, params)
        except Exception as exc:
            log.exception("sim %s: failed to apply %s", self.device_id, cmd.action)
            return AckMessage(
                device_id=self.device_id, command_id=cmd.command_id,
                status=AckStatus.ERROR, error=str(exc),
            )

        self.commands_handled += 1
        self._last_command_id = cmd.command_id
        return AckMessage(
            device_id=self.device_id, command_id=cmd.command_id,
            status=AckStatus.APPLIED, latency_ms=max(0, now_ms() - received),
        )

    def _apply(self, action: CommandAction, params: Any) -> None:
        if action is CommandAction.SET_LIGHT:
            self.light = LightState(
                state=params.state,
                color=params.color if params.color is not None else self.light.color,
                brightness=params.brightness if params.brightness is not None else self.light.brightness,
            )
            log.info(
                "sim %s: LED -> %s %s @%d%%",
                self.device_id, self.light.state.value, self.light.color.to_hex(),
                self.light.brightness,
            )
        elif action is CommandAction.SET_FAN:
            speed = params.speed if params.speed is not None else (
                100 if params.state is PowerState.ON else 0
            )
            self.fan = FanState(state=params.state, speed=speed)
            log.info("sim %s: FAN -> %s @%d%%", self.device_id, self.fan.state.value, self.fan.speed)
        elif action is CommandAction.SET_LCD:
            self.lcd = LcdState(line1=params.line1, line2=params.line2)
            log.info("sim %s: LCD -> %r / %r", self.device_id, self.lcd.line1, self.lcd.line2)
        elif action is CommandAction.IDENTIFY:
            log.info("sim %s: IDENTIFY (a real node would blink its LED)", self.device_id)
        elif action is CommandAction.REBOOT:
            log.info("sim %s: REBOOT -- resetting actuator state and uptime", self.device_id)
            self.light, self.fan, self.lcd = LightState(), FanState(), LcdState()
            self._started_at = time.monotonic()
            self._dedup.clear()
        elif action is CommandAction.REQUEST_STATE:
            pass  # the unconditional state publish below satisfies this

    # -------------------------------------------------------- mqtt plumbing --
    def _on_connect(self, client: mqtt.Client, userdata: Any, flags: Any, rc: Any, props: Any = None) -> None:
        if getattr(rc, "is_failure", False) or (isinstance(rc, int) and rc != 0):
            log.error("sim %s: connection refused (%s)", self.device_id, rc)
            return
        self._connected.set()
        log.info("sim %s: connected", self.device_id)
        for topic, qos in topics.device_subscriptions(self.device_id):
            client.subscribe(topic, qos=qos)
        self._publish(topics.status_topic(self.device_id), self._status(online=True), retain=True)
        self.publish_state()

    def _on_disconnect(self, client: mqtt.Client, userdata: Any, *args: Any) -> None:
        self._connected.clear()
        log.warning("sim %s: disconnected", self.device_id)

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        try:
            cmd = CommandMessage.model_validate_json(msg.payload)
        except Exception as exc:
            log.warning("sim %s: dropping malformed command: %s", self.device_id, exc)
            return
        if cmd.device_id != self.device_id and msg.topic != topics.DEVICE_COMMAND:
            return
        if cmd.device_id != self.device_id:
            return  # broadcast topic, but addressed elsewhere

        ack = self.handle_command(cmd)
        # Ack first, then the retained state: an observer must never see an ack
        # for a state change it has not been told about.
        self._publish(topics.ack_topic(self.device_id), ack)
        self.publish_state()

    def publish_state(self) -> DeviceStateMessage:
        self._seq += 1
        state = DeviceStateMessage(
            device_id=self.device_id,
            seq=self._seq,
            role=DeviceRole.VIRTUAL,
            mode=RunMode.MOCK,
            light=self.light,
            fan=self.fan,
            lcd=self.lcd,
            firmware=FIRMWARE_VERSION,
            uptime_s=int(time.monotonic() - self._started_at),
            rssi=self._rng.randint(-72, -45),
            last_command_id=self._last_command_id,
        )
        self._publish(topics.state_topic(self.device_id), state, retain=True)
        return state

    def _status(self, *, online: bool, reason: str | None = None) -> StatusMessage:
        return StatusMessage(
            device_id=self.device_id,
            online=online,
            role=DeviceRole.VIRTUAL,
            mode=RunMode.MOCK,
            ip="127.0.0.1",
            firmware=FIRMWARE_VERSION,
            reason=reason,
        )

    def _publish(self, topic: str, message: Any, *, retain: bool | None = None) -> None:
        payload = encode(message) if hasattr(message, "model_dump_json") else json.dumps(message).encode()
        if retain is None:
            retain = topics.should_retain(topic)
        self._client.publish(topic, payload, qos=1, retain=retain)

    def _simulate_dropout(self) -> None:
        """Drop the TCP link without a graceful goodbye, so the LWT fires."""
        log.warning("sim %s: simulating a %.1fs network dropout", self.device_id, self.disconnect_duration_s)
        self._client.loop_stop()
        # _sock_close hangs up without sending DISCONNECT, which is what makes
        # the broker publish our Last-Will -- a clean disconnect would not.
        try:
            self._client._sock_close()  # noqa: SLF001 - deliberate ungraceful drop
        except Exception:
            log.debug("sim: socket already closed", exc_info=True)
        self._connected.clear()
        self._stop.wait(self.disconnect_duration_s)
        if self._stop.is_set():
            return
        try:
            self._client.reconnect()
            self._client.loop_start()
            self._connected.wait(5.0)
            log.info("sim %s: reconnected after dropout", self.device_id)
        except Exception:
            log.exception("sim %s: reconnect failed", self.device_id)

    # ----------------------------------------------------------- introspection --
    def snapshot(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "connected": self.connected,
            "firmware": FIRMWARE_VERSION,
            "light": self.light.model_dump(mode="json"),
            "fan": self.fan.model_dump(mode="json"),
            "lcd": self.lcd.model_dump(mode="json"),
            "telemetry_sent": self.telemetry_sent,
            "commands_handled": self.commands_handled,
            "duplicates_rejected": self.duplicates_rejected,
            "faults": self.faults.active(),
            "room": {
                "temperature_c": round(self.room.temperature_c, 2),
                "humidity_pct": round(self.room.humidity_pct, 2),
            },
        }
