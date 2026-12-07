"""Live view of every device the gateway has heard from.

The registry is deliberately *derived*: it only ever changes in response to a
message that actually arrived on MQTT. Nothing in the API writes a device
state directly -- a command updates the UI only once the device echoes the new
state back. That is what makes the dashboard honest about what the hardware is
really doing, in both mock and real mode.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from homepilot_contracts import (
    AckMessage,
    DeviceRole,
    DeviceStateMessage,
    FanState,
    LightState,
    RunMode,
    SensorReadings,
    StatusMessage,
    TelemetryMessage,
    now_ms,
)

log = logging.getLogger(__name__)

# The ``reason`` the firmware writes into its Last Will (buildLastWill in
# firmware/shared/homepilot_messages.h).
WILL_REASON = "connection lost"

# How soon after a node's ``online`` a will is taken to be the previous
# session's. The nodes use a 30 s keepalive, so a broker gives up on a silent
# session after 45 s; the margin covers brokers that check keepalive lazily.
STALE_WILL_S = 60


@dataclass
class DeviceRecord:
    """Everything known about one device, assembled from its MQTT traffic."""

    device_id: str
    role: DeviceRole = DeviceRole.VIRTUAL
    mode: RunMode = RunMode.MOCK
    online: bool = False
    ip: str | None = None
    firmware: str = "0.0.0"
    rssi: int | None = None
    uptime_s: int | None = None
    last_seen_ts: int = field(default_factory=now_ms)
    last_telemetry_ts: int | None = None
    last_state_ts: int | None = None
    light: LightState = field(default_factory=LightState)
    fan: FanState = field(default_factory=FanState)
    readings: SensorReadings | None = None
    last_command_id: str | None = None
    last_ack_status: str | None = None
    telemetry_count: int = 0
    command_count: int = 0
    # When the current MQTT session announced itself online. Only used to
    # recognise a stale Last Will from the session before it (see
    # ``DeviceRegistry.is_stale_will``); not part of the API payload.
    online_since_ts: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "role": self.role.value,
            "mode": self.mode.value,
            "online": self.online,
            "ip": self.ip,
            "firmware": self.firmware,
            "rssi": self.rssi,
            "uptime_s": self.uptime_s,
            "last_seen_ts": self.last_seen_ts,
            "last_telemetry_ts": self.last_telemetry_ts,
            "last_state_ts": self.last_state_ts,
            # color_hex alongside the RGB triple: the dashboard needs a CSS
            # colour, and the contract's wire format is the triple.
            "light": {**self.light.model_dump(mode="json"), "color_hex": self.light.color.to_hex()},
            "fan": self.fan.model_dump(mode="json"),
            "readings": self.readings.model_dump(mode="json") if self.readings else None,
            "last_command_id": self.last_command_id,
            "last_ack_status": self.last_ack_status,
            "telemetry_count": self.telemetry_count,
            "command_count": self.command_count,
        }


class DeviceRegistry:
    """Collection of :class:`DeviceRecord`, updated only from inbound MQTT."""

    def __init__(self, offline_after_s: int = 90, stale_will_s: int = STALE_WILL_S) -> None:
        self._devices: dict[str, DeviceRecord] = {}
        self._offline_after_ms = offline_after_s * 1000
        self._stale_will_ms = stale_will_s * 1000

    # ------------------------------------------------------------ accessors --
    def get(self, device_id: str) -> DeviceRecord | None:
        return self._devices.get(device_id)

    def ensure(self, device_id: str) -> DeviceRecord:
        rec = self._devices.get(device_id)
        if rec is None:
            rec = DeviceRecord(device_id=device_id)
            self._devices[device_id] = rec
            log.info("registry: discovered device %s", device_id)
        return rec

    def all(self) -> list[DeviceRecord]:
        return list(self._devices.values())

    def as_list(self) -> list[dict[str, Any]]:
        return [d.to_dict() for d in self._devices.values()]

    def __len__(self) -> int:
        return len(self._devices)

    def __contains__(self, device_id: object) -> bool:
        return device_id in self._devices

    # --------------------------------------------------------- mqtt ingest --
    def apply_telemetry(self, msg: TelemetryMessage) -> DeviceRecord:
        rec = self.ensure(msg.device_id)
        rec.role = msg.role
        rec.mode = msg.mode
        rec.readings = msg.readings
        rec.last_telemetry_ts = msg.ts
        rec.last_seen_ts = msg.ts
        rec.online = True
        rec.telemetry_count += 1
        if msg.rssi is not None:
            rec.rssi = msg.rssi
        if msg.uptime_s is not None:
            rec.uptime_s = msg.uptime_s
        return rec

    def apply_state(self, msg: DeviceStateMessage) -> DeviceRecord:
        rec = self.ensure(msg.device_id)
        rec.role = msg.role
        rec.mode = msg.mode
        rec.light = msg.light
        rec.fan = msg.fan
        rec.firmware = msg.firmware
        rec.last_state_ts = msg.ts
        rec.last_seen_ts = msg.ts
        rec.online = True
        if msg.rssi is not None:
            rec.rssi = msg.rssi
        if msg.uptime_s is not None:
            rec.uptime_s = msg.uptime_s
        if msg.last_command_id:
            rec.last_command_id = msg.last_command_id
        return rec

    def is_stale_will(self, msg: StatusMessage) -> bool:
        """True for a Last Will left over from the device's previous session.

        A node that reboots never sends DISCONNECT, so the broker still holds
        the old session and its will. The node is back and has published
        ``online`` long before the broker gives up on the old session (up to
        1.5 x keepalive later) or drops it on takeover, and the old will then
        arrives *after* the new ``online``. Taken at face value it marks a
        healthy, freshly booted board offline, and -- since the will was built
        by the old image -- also rolls its firmware version back, which is how
        this showed up after an OTA update.

        The current session's own will cannot arrive that early: the broker
        only sends it once the node has been silent for 1.5 x keepalive, and
        the node said ``online`` when it connected. So a will that arrives
        within that window of the last ``online`` belongs to the old session.
        A board that really dies that soon is still caught, later, by the
        timeout sweep or by an unanswered command.
        """
        if msg.online or msg.reason != WILL_REASON:
            return False
        rec = self._devices.get(msg.device_id)
        if rec is None or not rec.online or rec.online_since_ts is None:
            return False
        return msg.ts - rec.online_since_ts < self._stale_will_ms

    def apply_status(self, msg: StatusMessage) -> DeviceRecord:
        rec = self.ensure(msg.device_id)
        if msg.online:
            # Every ``online`` is published on a fresh connect, and a reboot
            # usually lands here while the old session still counts as
            # online, so this moves on every one, not only on a transition.
            rec.online_since_ts = msg.ts
        rec.online = msg.online
        rec.role = msg.role
        rec.mode = msg.mode
        if msg.online:
            rec.ip = msg.ip or rec.ip
            rec.firmware = msg.firmware or rec.firmware
        elif rec.firmware == DeviceRecord.firmware:
            # An offline status is the will, written at boot by whichever
            # image was running then, so it must not overwrite a version the
            # node has since announced. With nothing better known -- the
            # gateway started and found only the retained will -- it is still
            # the best guess there is.
            rec.firmware = msg.firmware or rec.firmware
        rec.last_seen_ts = msg.ts
        return rec

    def apply_ack(self, msg: AckMessage) -> DeviceRecord:
        rec = self.ensure(msg.device_id)
        rec.last_command_id = msg.command_id
        rec.last_ack_status = msg.status.value
        rec.last_seen_ts = msg.ts
        rec.online = True
        rec.command_count += 1
        return rec

    # ---------------------------------------------------------- liveness --
    def sweep_offline(self, now: int | None = None) -> list[DeviceRecord]:
        """Mark devices silent for longer than the grace period as offline.

        Covers the case where a device vanishes without the broker noticing
        (power cut on a battery node, Wi-Fi dropout) so the LWT never fires.
        Returns the records whose state changed.

        Silence only means something for a device that would otherwise be
        talking. A sensor node publishes every few seconds, so its silence is
        evidence. A controller node publishes on connect and then only when it
        is commanded -- by design, since the contract gets its liveness from a
        retained status plus the broker's Last Will. Sweeping those on a timer
        declared a healthy, MQTT-connected controller offline a few minutes
        after the last command, which is how this was found. So a device that
        has never published telemetry is left to the LWT, and to
        ``mark_unresponsive`` below: a direct question going unanswered.
        """
        now = now or now_ms()
        changed: list[DeviceRecord] = []
        for rec in self._devices.values():
            if not rec.online or rec.telemetry_count == 0:
                continue
            if now - rec.last_seen_ts > self._offline_after_ms:
                rec.online = False
                changed.append(rec)
                log.warning(
                    "registry: %s marked offline (silent for %.0fs)",
                    rec.device_id, (now - rec.last_seen_ts) / 1000,
                )
        return changed

    def mark_unresponsive(self, device_id: str) -> DeviceRecord | None:
        """Mark a device offline because it did not answer a command.

        This is the liveness signal for a node that never speaks unasked: it
        was asked, and it said nothing. Unlike the sweep this needs no timer
        and no assumption about how chatty the device ought to be. A single
        retained status, an ack or any telemetry puts it back online.
        """
        rec = self._devices.get(device_id)
        if rec is None or not rec.online:
            return None
        rec.online = False
        log.warning("registry: %s marked offline (no ack to a command)", device_id)
        return rec

    def latest_readings(self) -> SensorReadings | None:
        """Most recent sensor sample across all devices.

        The LLM tools and the automation engine ask "what is the temperature",
        not "what is device X's temperature", so the newest sample wins.
        """
        best: tuple[int, SensorReadings] | None = None
        for rec in self._devices.values():
            if rec.readings and rec.last_telemetry_ts:
                if best is None or rec.last_telemetry_ts > best[0]:
                    best = (rec.last_telemetry_ts, rec.readings)
        return best[1] if best else None

    def primary_controller(self, preferred: str | None = None) -> DeviceRecord | None:
        """Pick the device that actuators commands should target.

        Preference order: the configured controller id, then any online
        controller/virtual node, then any known device.
        """
        if preferred and (rec := self._devices.get(preferred)):
            return rec
        online = [d for d in self._devices.values() if d.online]
        for pool in (online, list(self._devices.values())):
            for d in pool:
                if d.role in (DeviceRole.CONTROLLER_NODE, DeviceRole.VIRTUAL):
                    return d
            if pool:
                return pool[0]
        return None
