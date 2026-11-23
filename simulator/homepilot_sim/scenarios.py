"""Named simulator scenarios.

Each scenario pre-configures the virtual device so a demo or a test can be
reproduced with one flag instead of a list of tuning arguments::

    python -m homepilot_sim --scenario hot_room
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    overrides: dict[str, Any]
    room: dict[str, Any] | None = None
    forced: dict[str, Any] | None = None


SCENARIOS: dict[str, Scenario] = {
    "normal": Scenario(
        name="normal",
        description="Steady, plausible telemetry. The default.",
        overrides={},
    ),
    "hot_room": Scenario(
        name="hot_room",
        description="Room sits above 32 °C so temperature rules and RuleChain alerts fire.",
        overrides={},
        room={"base_temp_c": 33.5, "diurnal_amplitude_c": 1.5},
    ),
    "night_motion": Scenario(
        name="night_motion",
        description="Dark room with frequent motion: exercises 'motion AND low light -> LED on'.",
        overrides={},
        forced={"light_raw": 120, "light_lux_est": 1.0, "motion": True},
    ),
    "flaky_network": Scenario(
        name="flaky_network",
        description="Periodic ungraceful disconnects so LWT, offline badges and reconnection show up.",
        overrides={"disconnect_probability": 0.12, "disconnect_duration_s": 8.0},
    ),
    "faulty_sensor": Scenario(
        name="faulty_sensor",
        description="Intermittent DHT20 read failures plus a stuck sensor: feeds the anomaly detector.",
        overrides={"sensor_fault_probability": 0.15},
    ),
    "stuck_sensor": Scenario(
        name="stuck_sensor",
        description="DHT20 latched on one value -- the flatline fault the detector is tuned for.",
        overrides={},
    ),
    "sensor_dropout": Scenario(
        name="sensor_dropout",
        description="All sensors read zero, as with a disconnected I2C bus.",
        overrides={},
    ),
}


def apply(device: Any, name: str) -> Scenario:
    """Configure ``device`` for scenario ``name``; raise KeyError if unknown."""
    if name not in SCENARIOS:
        raise KeyError(f"unknown scenario {name!r}; choose from {', '.join(sorted(SCENARIOS))}")
    sc = SCENARIOS[name]
    for key, value in sc.overrides.items():
        setattr(device, key, value)
    if sc.room:
        for key, value in sc.room.items():
            setattr(device.room, key, value)
        device.room.temperature_c = device.room.base_temp_c
    if sc.forced:
        device.faults.force.update(sc.forced)
    if name == "stuck_sensor":
        device.faults.stuck = True
    if name == "sensor_dropout":
        device.faults.dropout = True
    return sc
