"""Telemetry ingest pipeline.

One sample arriving on MQTT fans out to, in order:

1. the device registry (so the API has a live snapshot),
2. SQLite (history for charts and for training the anomaly model),
3. the anomaly detector (optional; emits an event + MQTT message when abnormal),
4. the automation engine (rules fire on the sample that made them true),
5. the WebSocket bus (dashboards update),
6. the CoreIOT bridge (optional upstream forwarding).

Steps 3-6 are best-effort: a failure there is logged and must never stop the
sample being recorded, because losing history is worse than losing a rule
evaluation.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Protocol

from homepilot_contracts import (
    AnomalyEvent,
    DeviceRole,
    DeviceStateMessage,
    SensorReadings,
    StatusMessage,
    TelemetryMessage,
    now_ms,
    topics,
)

from ..bus import EventBus
from ..coreiot.client import anomaly_values
from ..db import Database
from ..mqtt.client import MqttBridge
from ..registry import WILL_REASON, DeviceRegistry
from .automation import AutomationEngine

log = logging.getLogger(__name__)


class AnomalyDetectorProtocol(Protocol):
    """Minimal surface the pipeline needs from the ML component."""

    @property
    def ready(self) -> bool: ...

    def score(self, readings: SensorReadings) -> AnomalyEvent | None: ...


class CoreIotSinkProtocol(Protocol):
    async def publish_telemetry(
        self, readings: SensorReadings, ts: int, extra: dict[str, Any] | None = None
    ) -> bool: ...
    async def publish_attributes(self, attrs: dict[str, Any]) -> bool: ...
    # Gateway API (T15): each node as its own CoreIOT device. No-ops unless
    # the client runs in gateway mode.
    async def device_connect(self, device: str, device_type: str) -> bool: ...
    async def device_disconnect(self, device: str) -> bool: ...
    async def device_telemetry(
        self, device: str, device_type: str, ts: int, values: dict[str, Any]
    ) -> bool: ...
    async def device_attributes(
        self, device: str, device_type: str, attrs: dict[str, Any]
    ) -> bool: ...


#: CoreIOT device type for each node role, used when the gateway creates the
#: node's device through ``v1/gateway/connect``.
COREIOT_DEVICE_TYPE = {
    DeviceRole.SENSOR_NODE: "HomePilot sensor node",
    DeviceRole.CONTROLLER_NODE: "HomePilot controller node",
    DeviceRole.VIRTUAL: "HomePilot virtual node",
}


class TelemetryService:
    def __init__(
        self,
        *,
        registry: DeviceRegistry,
        db: Database,
        bus: EventBus,
        mqtt: MqttBridge,
        automation: AutomationEngine | None = None,
        detector: AnomalyDetectorProtocol | None = None,
        coreiot: CoreIotSinkProtocol | None = None,
        publish_anomalies: bool = True,
        commands: Any = None,
    ) -> None:
        self._registry = registry
        self._commands = commands
        self._will_checks: set[asyncio.Task[None]] = set()
        self._db = db
        self._bus = bus
        self._mqtt = mqtt
        self._automation = automation
        self._detector = detector
        self._coreiot = coreiot
        self._publish_anomalies = publish_anomalies
        self.samples_ingested = 0
        self.anomalies_detected = 0

    # ----------------------------------------------------------- handlers --
    async def handle_telemetry(self, msg: TelemetryMessage) -> None:
        """MQTT handler for ``homepilot/sensors/+/telemetry``."""
        self.samples_ingested += 1
        rec = self._registry.apply_telemetry(msg)
        r = msg.readings

        await self._db.insert_telemetry(
            msg.device_id, msg.ts,
            temperature_c=r.temperature_c, humidity_pct=r.humidity_pct,
            light_raw=r.light_raw, light_lux_est=r.light_lux_est,
            motion=r.motion, mode=msg.mode.value,
        )

        self._bus.emit(
            "telemetry",
            device_id=msg.device_id,
            ts=msg.ts,
            mode=msg.mode.value,
            readings=r.model_dump(mode="json", exclude_none=True),
            health={k: v.value for k, v in msg.health.items()},
            rssi=msg.rssi,
            device=rec.to_dict(),
        )

        verdict = await self._run_detector(msg)
        await self._run_automation(r)
        await self._forward_coreiot(r, msg.ts, verdict)
        await self._forward_node_telemetry(msg, verdict)

    async def handle_state(self, msg: DeviceStateMessage) -> None:
        """MQTT handler for ``homepilot/devices/+/state`` -- the UI's source of truth."""
        rec = self._registry.apply_state(msg)
        log.debug("state %s light=%s fan=%s", msg.device_id, msg.light.state, msg.fan.state)
        self._bus.emit("device_state", device_id=msg.device_id, device=rec.to_dict())
        if self._coreiot is not None:
            attrs = {
                "light_state": msg.light.state.value,
                "light_color": msg.light.color.to_hex(),
                "light_brightness": msg.light.brightness,
                "fan_state": msg.fan.state.value,
                "fan_speed": msg.fan.speed,
                "firmware": msg.firmware,
                "mode": msg.mode.value,
            }
            try:
                await self._coreiot.publish_attributes(attrs)
            except Exception:
                log.debug("coreiot: attribute push failed", exc_info=True)
            # T15: the same state on the controller's own device, plus a
            # telemetry point so CoreIOT keeps a history of the actuators.
            dtype = COREIOT_DEVICE_TYPE.get(rec.role, COREIOT_DEVICE_TYPE[DeviceRole.VIRTUAL])
            try:
                await self._coreiot.device_attributes(msg.device_id, dtype, attrs)
                await self._coreiot.device_telemetry(
                    msg.device_id, dtype, msg.ts,
                    {
                        "light_on": msg.light.state.value == "on",
                        "fan_on": msg.fan.state.value == "on",
                        "fan_speed": msg.fan.speed,
                    },
                )
            except Exception:
                log.debug("coreiot: node state push failed", exc_info=True)

    async def handle_status(self, msg: StatusMessage) -> None:
        """MQTT handler for ``homepilot/devices/+/status`` (presence / LWT)."""
        if self._registry.is_stale_will(msg):
            # The previous session's will, arriving after the rebooted node is
            # already back. Acting on it would show the node offline, roll its
            # firmware version back and disconnect it on CoreIOT.
            log.info("presence: ignoring stale last will from %s's previous session", msg.device_id)
            return
        was_online = (rec := self._registry.get(msg.device_id)) is not None and rec.online
        rec = self._registry.apply_status(msg)
        if was_online != msg.online:
            text = f"{msg.device_id} is {'online' if msg.online else 'offline'}"
            log.info("presence: %s", text)
            await self._db.add_event(
                msg.ts, "device_presence", text,
                severity="info" if msg.online else "warning",
                device_id=msg.device_id,
                data={"online": msg.online, "reason": msg.reason, "ip": msg.ip},
            )
        self._bus.emit(
            "device_status", device_id=msg.device_id, online=msg.online, device=rec.to_dict()
        )
        if self._coreiot is not None:
            dtype = COREIOT_DEVICE_TYPE.get(rec.role, COREIOT_DEVICE_TYPE[DeviceRole.VIRTUAL])
            try:
                if msg.online:
                    await self._coreiot.device_connect(msg.device_id, dtype)
                    await self._coreiot.device_attributes(
                        msg.device_id, dtype,
                        {k: v for k, v in {"ip": msg.ip, "role": rec.role.value}.items() if v},
                    )
                else:
                    await self._coreiot.device_disconnect(msg.device_id)
            except Exception:
                log.debug("coreiot: node presence push failed", exc_info=True)
        if not msg.online and msg.reason == WILL_REASON and rec.role == DeviceRole.CONTROLLER_NODE:
            self._check_will(msg.device_id)

    def _check_will(self, device_id: str) -> None:
        """Ask a controller whether it is really gone.

        A will is retained on the broker. A gateway that starts after the
        controller's last reboot can find the previous session's will there
        and nothing newer -- the node's own ``online`` was published before the
        will and the will replaced it. The controller then looks offline, is
        disconnected on CoreIOT, and stays that way because it speaks only
        when spoken to. So the gateway asks: a board that answers publishes
        its state, which puts it back online here and on CoreIOT. One that
        does not answer stays offline, as the will said.
        """
        if self._commands is None:
            return

        async def ask() -> None:
            try:
                result = await self._commands.send(
                    "request_state", device_id=device_id, issued_by="system",
                )
            except Exception:
                log.debug("presence: could not ask %s for its state", device_id, exc_info=True)
                return
            if getattr(result, "acknowledged", False):
                log.info("presence: %s answered after its last will; it is online", device_id)

        task = asyncio.get_running_loop().create_task(ask())
        self._will_checks.add(task)
        task.add_done_callback(self._will_checks.discard)

    # ------------------------------------------------------------ stages --
    async def _run_detector(self, msg: TelemetryMessage) -> AnomalyEvent | None:
        if self._detector is None or not self._detector.ready:
            return None
        try:
            event = self._detector.score(msg.readings)
        except Exception:
            log.exception("anomaly detector raised; ignoring this sample")
            return None
        if event is None:
            return None
        event.device_id = msg.device_id
        if not event.is_anomaly:
            self._bus.emit("anomaly_score", device_id=msg.device_id, score=event.score, is_anomaly=False)
            return event

        self.anomalies_detected += 1
        log.warning("anomaly on %s: %s (score=%.4f)", msg.device_id, event.reason, event.score)
        await self._db.add_event(
            event.ts, "anomaly", event.reason or "anomalous sensor reading",
            severity=event.severity, device_id=msg.device_id,
            data={"score": event.score, "features": event.features},
        )
        self._bus.emit("anomaly", **event.model_dump(mode="json", by_alias=True))
        if self._publish_anomalies:
            self._mqtt.publish(topics.ANOMALY_EVENT, event, qos=1, retain=False)
        return event

    async def _run_automation(self, readings: SensorReadings) -> None:
        if self._automation is None:
            return
        try:
            await self._automation.evaluate(readings)
        except Exception:
            log.exception("automation evaluation failed for this sample")

    async def _forward_coreiot(
        self, readings: SensorReadings, ts: int, verdict: AnomalyEvent | None = None
    ) -> None:
        """Readings and the detector's verdict go up as ONE telemetry message.

        Every verdict is sent, normal ones included, so CoreIOT can chart the
        score. It must ride in the same message as the readings: the CoreIOT
        rule chain evaluates each telemetry message on its own, and a separate
        message with no ``temperature_c`` reads as "not hot", clears the
        temperature alarm and turns the fan off -- then the next sample raises
        the alarm again. Sent apart, that flapped the fan on/off and spammed a
        notification per sample on the live tenant.
        """
        if self._coreiot is None:
            return
        try:
            extra = anomaly_values(verdict) if verdict is not None else None
            await self._coreiot.publish_telemetry(readings, ts, extra)
        except Exception:
            log.debug("coreiot: telemetry forward failed", exc_info=True)

    async def _forward_node_telemetry(
        self, msg: TelemetryMessage, verdict: AnomalyEvent | None
    ) -> None:
        """T15: the sample on the sensor node's own CoreIOT device."""
        if self._coreiot is None:
            return
        values = msg.readings.model_dump(mode="json", exclude_none=True)
        if verdict is not None:
            values.update(anomaly_values(verdict))
        if msg.rssi is not None:
            values["rssi"] = msg.rssi
        dtype = COREIOT_DEVICE_TYPE.get(msg.role, COREIOT_DEVICE_TYPE[DeviceRole.VIRTUAL])
        try:
            await self._coreiot.device_telemetry(msg.device_id, dtype, msg.ts, values)
        except Exception:
            log.debug("coreiot: node telemetry push failed", exc_info=True)

    # ------------------------------------------------------------- stats --
    def stats(self) -> dict[str, Any]:
        return {
            "samples_ingested": self.samples_ingested,
            "anomalies_detected": self.anomalies_detected,
            "devices_known": len(self._registry),
            "detector_ready": bool(self._detector and self._detector.ready),
        }

    async def prune(self, retention_hours: int) -> int:
        cutoff = now_ms() - retention_hours * 3600 * 1000
        removed = await self._db.prune_telemetry(cutoff)
        if removed:
            log.info("pruned %d telemetry rows older than %dh", removed, retention_hours)
        return removed
