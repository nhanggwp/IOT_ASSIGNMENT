"""HomePilot MQTT topic namespace.

Single source of truth for every topic used by firmware, the virtual ESP32
simulator and the gateway. Firmware mirrors these strings in
``firmware/shared/homepilot_protocol.h`` -- keep both in sync.

Two addressing forms exist for every channel:

* **broadcast / flat** -- ``homepilot/devices/command``: every device receives it.
* **targeted** -- ``homepilot/devices/<device_id>/command``: one device only.

Devices subscribe to both. The gateway publishes targeted messages when a
``device_id`` is known and falls back to the flat topic otherwise.
"""

from __future__ import annotations

ROOT = "homepilot"

# --- flat (broadcast) topics, exactly as specified in the system contract ---
SENSOR_TELEMETRY = f"{ROOT}/sensors/telemetry"
DEVICE_COMMAND = f"{ROOT}/devices/command"
DEVICE_STATE = f"{ROOT}/devices/state"
DEVICE_ACK = f"{ROOT}/devices/ack"
DEVICE_STATUS = f"{ROOT}/devices/status"

# --- gateway-originated side channels ---
GATEWAY_EVENT = f"{ROOT}/gateway/event"
GATEWAY_STATUS = f"{ROOT}/gateway/status"
ANOMALY_EVENT = f"{ROOT}/gateway/anomaly"

# --- wildcards the gateway subscribes to ---
SUB_SENSOR_TELEMETRY = f"{ROOT}/sensors/+/telemetry"
SUB_DEVICE_STATE = f"{ROOT}/devices/+/state"
SUB_DEVICE_ACK = f"{ROOT}/devices/+/ack"
SUB_DEVICE_STATUS = f"{ROOT}/devices/+/status"

GATEWAY_SUBSCRIPTIONS: tuple[tuple[str, int], ...] = (
    (SENSOR_TELEMETRY, 1),
    (SUB_SENSOR_TELEMETRY, 1),
    (DEVICE_STATE, 1),
    (SUB_DEVICE_STATE, 1),
    (DEVICE_ACK, 1),
    (SUB_DEVICE_ACK, 1),
    (DEVICE_STATUS, 1),
    (SUB_DEVICE_STATUS, 1),
)
"""(topic_filter, qos) pairs the gateway subscribes to on connect."""


def telemetry_topic(device_id: str) -> str:
    """Targeted telemetry topic for ``device_id``."""
    return f"{ROOT}/sensors/{device_id}/telemetry"


def command_topic(device_id: str | None = None) -> str:
    """Targeted command topic, or the broadcast topic when ``device_id`` is None."""
    return DEVICE_COMMAND if not device_id else f"{ROOT}/devices/{device_id}/command"


def state_topic(device_id: str) -> str:
    return f"{ROOT}/devices/{device_id}/state"


def ack_topic(device_id: str) -> str:
    return f"{ROOT}/devices/{device_id}/ack"


def status_topic(device_id: str) -> str:
    """Last-Will-and-Testament topic for ``device_id`` (published retained)."""
    return f"{ROOT}/devices/{device_id}/status"


def device_subscriptions(device_id: str) -> tuple[tuple[str, int], ...]:
    """(topic_filter, qos) pairs a device (real or virtual) subscribes to."""
    return ((DEVICE_COMMAND, 1), (command_topic(device_id), 1))


def device_id_from_topic(topic: str) -> str | None:
    """Extract the device id from a targeted topic, or None for a flat topic.

    >>> device_id_from_topic("homepilot/devices/esp32-a/state")
    'esp32-a'
    >>> device_id_from_topic("homepilot/devices/state") is None
    True
    """
    parts = topic.split("/")
    if len(parts) == 4 and parts[0] == ROOT:
        return parts[2]
    return None


# Retain flags: state and status are retained so a late-joining gateway or
# dashboard immediately learns the current world without waiting for a change.
RETAINED_TOPICS = frozenset({DEVICE_STATE, DEVICE_STATUS})


def should_retain(topic: str) -> bool:
    """True when ``topic`` is a state/status topic that must be published retained."""
    return topic.endswith("/state") or topic.endswith("/status")
