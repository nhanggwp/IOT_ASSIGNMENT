"""Pydantic models for every HomePilot MQTT payload.

Every message on the wire is an **envelope** -- a small, fixed header plus a
typed ``payload``. The header makes messages traceable (``msg_id``), orderable
(``seq``, ``ts``) and attributable (``device_id``), and lets consumers reject
payloads they do not understand (``schema``).

The same models are used by:

* the FastAPI gateway (parsing inbound MQTT, building outbound commands),
* the virtual ESP32 simulator (building telemetry, parsing commands),
* the test-suite (round-trip and contract tests),
* ``scripts/export_json_schema.py`` which renders ``docs/schemas/*.json`` for
  the C++ firmware authors.
"""

from __future__ import annotations

import time
import uuid
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA_VERSION = "v1"


def now_ms() -> int:
    """Current UTC time in epoch milliseconds (the contract's only time unit)."""
    return int(time.time() * 1000)


def new_id() -> str:
    """Fresh lowercase hex id used for ``msg_id`` / ``command_id``."""
    return uuid.uuid4().hex


# --------------------------------------------------------------------------- #
# Enumerations
# --------------------------------------------------------------------------- #
class DeviceRole(str, Enum):
    SENSOR_NODE = "sensor_node"
    CONTROLLER_NODE = "controller_node"
    VIRTUAL = "virtual"


class RunMode(str, Enum):
    MOCK = "mock"
    REAL = "real"


class PowerState(str, Enum):
    ON = "on"
    OFF = "off"


class CommandAction(str, Enum):
    SET_LIGHT = "set_light"
    SET_FAN = "set_fan"
    SET_LCD = "set_lcd"
    REQUEST_STATE = "request_state"
    IDENTIFY = "identify"
    REBOOT = "reboot"


class AckStatus(str, Enum):
    ACCEPTED = "accepted"
    APPLIED = "applied"
    REJECTED = "rejected"
    DUPLICATE = "duplicate"
    ERROR = "error"


class CommandOrigin(str, Enum):
    USER = "user"
    LLM = "llm"
    AUTOMATION = "automation"
    COREIOT = "coreiot"
    SYSTEM = "system"
    TEST = "test"


class SensorHealth(str, Enum):
    OK = "ok"
    STALE = "stale"
    FAULT = "fault"
    ABSENT = "absent"


# --------------------------------------------------------------------------- #
# Value objects
# --------------------------------------------------------------------------- #
Channel = Annotated[int, Field(ge=0, le=255)]


class RGB(BaseModel):
    """24-bit colour. Firmware writes these straight to the RGB LED driver."""

    model_config = ConfigDict(extra="forbid")

    r: Channel = 0
    g: Channel = 0
    b: Channel = 0

    @classmethod
    def from_hex(cls, value: str) -> RGB:
        """Parse ``#rrggbb`` / ``rrggbb`` (and the 3-digit short form)."""
        raw = value.strip().lstrip("#")
        if len(raw) == 3:
            raw = "".join(ch * 2 for ch in raw)
        if len(raw) != 6:
            raise ValueError(f"invalid hex colour: {value!r}")
        try:
            n = int(raw, 16)
        except ValueError as exc:  # pragma: no cover - defensive
            raise ValueError(f"invalid hex colour: {value!r}") from exc
        return cls(r=(n >> 16) & 0xFF, g=(n >> 8) & 0xFF, b=n & 0xFF)

    def to_hex(self) -> str:
        return f"#{self.r:02x}{self.g:02x}{self.b:02x}"


class LightState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: PowerState = PowerState.OFF
    color: RGB = Field(default_factory=RGB)
    brightness: Annotated[int, Field(ge=0, le=100)] = 100


class FanState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: PowerState = PowerState.OFF
    speed: Annotated[int, Field(ge=0, le=100)] = 0

    @model_validator(mode="after")
    def _coherent(self) -> FanState:
        # A fan that is "on" at speed 0 is meaningless; normalise to a usable
        # default so firmware never receives a contradictory target.
        if self.state is PowerState.ON and self.speed == 0:
            object.__setattr__(self, "speed", 100)
        if self.state is PowerState.OFF and self.speed != 0:
            object.__setattr__(self, "speed", 0)
        return self


class LcdState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line1: Annotated[str, Field(max_length=16)] = ""
    line2: Annotated[str, Field(max_length=16)] = ""


# --------------------------------------------------------------------------- #
# Envelope
# --------------------------------------------------------------------------- #
class Envelope(BaseModel):
    """Common header carried by every HomePilot MQTT message."""

    model_config = ConfigDict(extra="allow", use_enum_values=False)

    schema_: str = Field(alias="schema")
    msg_id: str = Field(default_factory=new_id)
    device_id: str = Field(min_length=1, max_length=64)
    ts: int = Field(default_factory=now_ms, description="epoch milliseconds, UTC")
    seq: int = Field(default=0, ge=0, description="monotonic per-device counter")

    @field_validator("device_id")
    @classmethod
    def _safe_device_id(cls, v: str) -> str:
        # device_id becomes part of an MQTT topic, so reject separators and
        # wildcards that would let a device publish outside its own namespace.
        if any(ch in v for ch in "/+#\0 "):
            raise ValueError("device_id must not contain '/', '+', '#', NUL or spaces")
        return v


# --------------------------------------------------------------------------- #
# Telemetry
# --------------------------------------------------------------------------- #
class SensorReadings(BaseModel):
    """One sample set. Every field is optional so a partially faulty node can
    still report what it does know rather than dropping the whole sample."""

    model_config = ConfigDict(extra="forbid")

    temperature_c: Annotated[float, Field(ge=-40, le=125)] | None = None
    humidity_pct: Annotated[float, Field(ge=0, le=100)] | None = None
    light_raw: Annotated[int, Field(ge=0, le=65535)] | None = None
    light_lux_est: Annotated[float, Field(ge=0)] | None = None
    motion: bool | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> SensorReadings:
        if all(
            getattr(self, f) is None
            for f in ("temperature_c", "humidity_pct", "light_raw", "light_lux_est", "motion")
        ):
            raise ValueError("telemetry must carry at least one reading")
        return self


class TelemetryMessage(Envelope):
    """``homepilot/sensors/telemetry`` -- sensor node to gateway."""

    schema_: Literal["homepilot.telemetry.v1"] = Field(
        default="homepilot.telemetry.v1", alias="schema"
    )
    role: DeviceRole = DeviceRole.SENSOR_NODE
    mode: RunMode = RunMode.MOCK
    readings: SensorReadings
    health: dict[str, SensorHealth] = Field(default_factory=dict)
    rssi: int | None = None
    uptime_s: int | None = Field(default=None, ge=0)


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
class SetLightParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: PowerState
    color: RGB | None = None
    brightness: Annotated[int, Field(ge=0, le=100)] | None = None


class SetFanParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: PowerState
    speed: Annotated[int, Field(ge=0, le=100)] | None = None


class SetLcdParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line1: Annotated[str, Field(max_length=16)] = ""
    line2: Annotated[str, Field(max_length=16)] = ""


class EmptyParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


#: Which params model validates which action. Used by :meth:`CommandMessage.typed_params`
#: and by the gateway's command validator so an invalid command never reaches a device.
ACTION_PARAMS: dict[CommandAction, type[BaseModel]] = {
    CommandAction.SET_LIGHT: SetLightParams,
    CommandAction.SET_FAN: SetFanParams,
    CommandAction.SET_LCD: SetLcdParams,
    CommandAction.REQUEST_STATE: EmptyParams,
    CommandAction.IDENTIFY: EmptyParams,
    CommandAction.REBOOT: EmptyParams,
}


class CommandMessage(Envelope):
    """``homepilot/devices/command`` -- gateway to device.

    ``command_id`` is the de-duplication key: a device that has already seen a
    ``command_id`` must acknowledge it with :attr:`AckStatus.DUPLICATE` and
    **not** re-apply the action.
    """

    schema_: Literal["homepilot.command.v1"] = Field(default="homepilot.command.v1", alias="schema")
    command_id: str = Field(default_factory=new_id, min_length=1, max_length=64)
    action: CommandAction
    params: dict[str, Any] = Field(default_factory=dict)
    issued_by: CommandOrigin = CommandOrigin.USER
    expires_at: int | None = Field(
        default=None, description="epoch ms after which a device must drop the command"
    )

    def typed_params(self) -> BaseModel:
        """Validate :attr:`params` against the model registered for :attr:`action`."""
        return ACTION_PARAMS[self.action].model_validate(self.params)

    def is_expired(self, now: int | None = None) -> bool:
        return self.expires_at is not None and (now or now_ms()) > self.expires_at


# --------------------------------------------------------------------------- #
# Acknowledgements
# --------------------------------------------------------------------------- #
class AckMessage(Envelope):
    """``homepilot/devices/ack`` -- device to gateway, closing the loop on a command."""

    schema_: Literal["homepilot.ack.v1"] = Field(default="homepilot.ack.v1", alias="schema")
    command_id: str
    status: AckStatus
    error: str | None = None
    latency_ms: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _error_required_on_failure(self) -> AckMessage:
        if self.status in (AckStatus.REJECTED, AckStatus.ERROR) and not self.error:
            raise ValueError(f"status={self.status.value} requires a non-empty 'error'")
        return self


# --------------------------------------------------------------------------- #
# Device state
# --------------------------------------------------------------------------- #
class DeviceStateMessage(Envelope):
    """``homepilot/devices/state`` -- retained snapshot of what a device is doing.

    This -- not the command -- is the dashboard's source of truth: the UI shows a
    light as on only once the device itself reports it on.
    """

    schema_: Literal["homepilot.state.v1"] = Field(default="homepilot.state.v1", alias="schema")
    role: DeviceRole = DeviceRole.CONTROLLER_NODE
    mode: RunMode = RunMode.MOCK
    light: LightState = Field(default_factory=LightState)
    fan: FanState = Field(default_factory=FanState)
    lcd: LcdState = Field(default_factory=LcdState)
    firmware: str = "0.0.0"
    uptime_s: int | None = Field(default=None, ge=0)
    rssi: int | None = None
    last_command_id: str | None = None


# --------------------------------------------------------------------------- #
# Connection status (LWT)
# --------------------------------------------------------------------------- #
class StatusMessage(Envelope):
    """``homepilot/devices/status`` -- retained presence.

    Published with ``online=true`` on connect and registered as the MQTT
    Last-Will-and-Testament with ``online=false`` so an ungraceful drop is
    still observed by the gateway.
    """

    schema_: Literal["homepilot.status.v1"] = Field(default="homepilot.status.v1", alias="schema")
    online: bool
    role: DeviceRole = DeviceRole.CONTROLLER_NODE
    mode: RunMode = RunMode.MOCK
    ip: str | None = None
    firmware: str = "0.0.0"
    reason: str | None = None


# --------------------------------------------------------------------------- #
# Gateway-originated events
# --------------------------------------------------------------------------- #
class AnomalyEvent(BaseModel):
    """Emitted by the gateway's Isolation Forest when a sample looks abnormal."""

    model_config = ConfigDict(extra="forbid")

    schema_: Literal["homepilot.anomaly.v1"] = Field(default="homepilot.anomaly.v1", alias="schema")
    event_id: str = Field(default_factory=new_id)
    device_id: str
    ts: int = Field(default_factory=now_ms)
    score: float = Field(description="anomaly score; lower is more anomalous")
    is_anomaly: bool
    severity: Literal["info", "warning", "critical"] = "warning"
    features: dict[str, float] = Field(default_factory=dict)
    reason: str = ""


#: ``schema`` string -> model, for dispatching an arbitrary inbound payload.
SCHEMA_REGISTRY: dict[str, type[BaseModel]] = {
    "homepilot.telemetry.v1": TelemetryMessage,
    "homepilot.command.v1": CommandMessage,
    "homepilot.ack.v1": AckMessage,
    "homepilot.state.v1": DeviceStateMessage,
    "homepilot.status.v1": StatusMessage,
    "homepilot.anomaly.v1": AnomalyEvent,
}
