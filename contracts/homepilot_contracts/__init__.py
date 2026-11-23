"""HomePilot shared contract: MQTT topics, payload models and codec.

Importing from this package is the only sanctioned way for the gateway, the
simulator or the test-suite to touch the wire format. ``MOCK_MODE`` changes
*who* publishes, never *what* is published -- which is what lets the virtual
ESP32 and the real board be swapped without touching the backend.
"""

from .codec import ContractError, decode, decode_as, encode, encode_str
from .dedup import CommandDeduper
from .models import (
    ACTION_PARAMS,
    RGB,
    SCHEMA_REGISTRY,
    SCHEMA_VERSION,
    AckMessage,
    AckStatus,
    AnomalyEvent,
    CommandAction,
    CommandMessage,
    CommandOrigin,
    DeviceRole,
    DeviceStateMessage,
    EmptyParams,
    Envelope,
    FanState,
    LcdState,
    LightState,
    PowerState,
    RunMode,
    SensorHealth,
    SensorReadings,
    SetFanParams,
    SetLcdParams,
    SetLightParams,
    StatusMessage,
    TelemetryMessage,
    new_id,
    now_ms,
)

__all__ = [
    "ACTION_PARAMS",
    "RGB",
    "SCHEMA_REGISTRY",
    "SCHEMA_VERSION",
    "AckMessage",
    "AckStatus",
    "AnomalyEvent",
    "CommandAction",
    "CommandDeduper",
    "CommandMessage",
    "CommandOrigin",
    "ContractError",
    "DeviceRole",
    "DeviceStateMessage",
    "EmptyParams",
    "Envelope",
    "FanState",
    "LcdState",
    "LightState",
    "PowerState",
    "RunMode",
    "SensorHealth",
    "SensorReadings",
    "SetFanParams",
    "SetLcdParams",
    "SetLightParams",
    "StatusMessage",
    "TelemetryMessage",
    "decode",
    "decode_as",
    "encode",
    "encode_str",
    "new_id",
    "now_ms",
    "topics",
]

__version__ = "0.3.0"
