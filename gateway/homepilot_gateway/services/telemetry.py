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

import logging
from typing import Any, Protocol

from homepilot_contracts import (
    AnomalyEvent,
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
from ..registry import DeviceRegistry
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
    ) -> None:
        self._registry = registry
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

    async def handle_state(self, msg: DeviceStateMessage) -> None:
        """MQTT handler for ``homepilot/devices/+/state`` -- the UI's source of truth."""
        rec = self._registry.apply_state(msg)
        log.debug("state %s light=%s fan=%s", msg.device_id, msg.light.state, msg.fan.state)
        self._bus.emit("device_state", device_id=msg.device_id, device=rec.to_dict())
        if self._coreiot is not None:
            try:
                await self._coreiot.publish_attributes(
                    {
                        "light_state": msg.light.state.value,
                        "light_color": msg.light.color.to_hex(),
                        "light_brightness": msg.light.brightness,
                        "fan_state": msg.fan.state.value,
                        "fan_speed": msg.fan.speed,
                        "firmware": msg.firmware,
                        "mode": msg.mode.value,
                    }
                )
            except Exception:
                log.debug("coreiot: attribute push failed", exc_info=True)

    async def handle_status(self, msg: StatusMessage) -> None:
        """MQTT handler for ``homepilot/devices/+/status`` (presence / LWT)."""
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
