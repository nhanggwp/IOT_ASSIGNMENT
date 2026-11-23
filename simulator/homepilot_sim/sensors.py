"""Physically-plausible sensor simulation for the virtual ESP32.

The point of this module is that the gateway, the automation engine and the
anomaly detector should not be able to tell -- from the data alone -- whether
they are talking to this simulator or to a DHT20 on a desk. Flat random noise
would make the rule engine and the ML pipeline look better than they are, so
the model reproduces the behaviour that actually makes those components hard:

* a diurnal temperature cycle with humidity anti-correlated to it,
* thermal inertia (the room does not jump to a new temperature instantly),
* a daylight curve plus an evening artificial-light step,
* motion that clusters into occupancy bursts rather than flipping per sample,
* **feedback from the actuators**: switching the fan on actually cools the
  room, and switching the LED on actually raises the measured light level.

That last point is what allows a genuine closed-loop test: a rule that says
"if the temperature is above 30 °C turn the fan on" will, in this simulator,
observably bring the temperature back down.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime

LIGHT_FULL_SCALE = 4095


@dataclass
class RoomModel:
    """A small lumped-parameter model of one room."""

    base_temp_c: float = 28.0
    diurnal_amplitude_c: float = 3.0
    base_humidity_pct: float = 70.0
    thermal_inertia: float = 0.08      # fraction of the gap closed per sample
    fan_cooling_c: float = 4.0         # steady-state drop with the fan at 100 %
    led_light_contribution: int = 900  # ADC counts added by the RGB LED at full
    seed: int | None = None

    temperature_c: float = field(init=False)
    humidity_pct: float = field(init=False)
    _rng: random.Random = field(init=False, repr=False)
    _motion_until: float = field(default=0.0, init=False)
    _occupancy_bias: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self._rng = random.Random(self.seed)
        self.temperature_c = self.base_temp_c
        self.humidity_pct = self.base_humidity_pct

    # ------------------------------------------------------------ ambience --
    def _target_temp(self, hour: float) -> float:
        """Where the room temperature is heading right now, before actuators."""
        return self.base_temp_c + self.diurnal_amplitude_c * math.sin(
            2 * math.pi * (hour - 9.0) / 24.0
        )

    @staticmethod
    def daylight(hour: float) -> float:
        """0..1 daylight factor, zero outside roughly 06:00-18:30."""
        if hour < 5.8 or hour > 18.4:
            return 0.0
        return max(0.0, math.sin(math.pi * (hour - 5.8) / (18.4 - 5.8)))

    # --------------------------------------------------------------- step --
    def step(
        self,
        *,
        now: datetime | None = None,
        fan_on: bool = False,
        fan_speed: int = 0,
        led_on: bool = False,
        led_brightness: int = 0,
    ) -> dict[str, float | int | bool]:
        """Advance the model one telemetry period and return a reading set."""
        now = now or datetime.now()
        hour = now.hour + now.minute / 60.0 + now.second / 3600.0

        # Temperature relaxes towards its target; the fan lowers that target.
        target = self._target_temp(hour)
        if fan_on:
            target -= self.fan_cooling_c * (max(fan_speed, 1) / 100.0)
        self.temperature_c += (target - self.temperature_c) * self.thermal_inertia
        self.temperature_c += self._rng.gauss(0, 0.12)

        # Warmer air at constant absolute moisture reads as lower RH.
        hum_target = self.base_humidity_pct - 1.8 * (self.temperature_c - self.base_temp_c)
        self.humidity_pct += (hum_target - self.humidity_pct) * 0.15 + self._rng.gauss(0, 0.4)
        self.humidity_pct = min(max(self.humidity_pct, 20.0), 99.0)

        # Light: daylight + evening lamps + the RGB LED's own contribution.
        light = self.daylight(hour) * 3500
        if 18.4 < hour < 23.0:
            light += 150
        if led_on:
            light += self.led_light_contribution * (max(led_brightness, 1) / 100.0)
        light += self._rng.gauss(0, 40)
        light_raw = int(min(max(light, 0), LIGHT_FULL_SCALE))

        # Motion arrives in bursts: once someone is in the room they stay a while.
        awake = 6.5 <= hour <= 23.0
        base_p = 0.18 if awake else 0.02
        if self._occupancy_bias > 0:
            self._occupancy_bias -= 1
            p = min(0.85, base_p + 0.55)
        else:
            p = base_p
            if self._rng.random() < base_p:
                self._occupancy_bias = self._rng.randint(2, 6)
        motion = self._rng.random() < p

        return {
            "temperature_c": round(self.temperature_c, 2),
            "humidity_pct": round(self.humidity_pct, 2),
            "light_raw": light_raw,
            "light_lux_est": round(self.raw_to_lux(light_raw), 1),
            "motion": motion,
        }

    @staticmethod
    def raw_to_lux(raw: int) -> float:
        """Approximate an LDR divider's ADC count as lux.

        Deliberately crude and documented as such: a real LDR needs a two-point
        calibration against a reference meter, which is a bench task listed in
        HARDWARE_TESTING.md. The same conversion lives in the firmware so both
        sides report the same number.
        """
        norm = min(max(raw / LIGHT_FULL_SCALE, 0.0), 1.0)
        return round(norm**2.2 * 2000.0, 1)


@dataclass
class FaultInjector:
    """Injects the sensor faults the anomaly detector is supposed to catch.

    Exposed over the simulator's control API so a demo can trigger a fault on
    cue instead of waiting for a random one.
    """

    stuck: bool = False
    dropout: bool = False
    offset_c: float = 0.0
    force: dict[str, float | bool] = field(default_factory=dict)
    _held: dict[str, float | int | bool] | None = field(default=None, init=False)

    def apply(self, reading: dict[str, float | int | bool]) -> dict[str, float | int | bool]:
        if self.dropout:
            return {
                "temperature_c": 0.0, "humidity_pct": 0.0,
                "light_raw": 0, "light_lux_est": 0.0, "motion": False,
            }
        if self.stuck:
            if self._held is None:
                self._held = dict(reading)
            return dict(self._held)
        self._held = None

        out = dict(reading)
        if self.offset_c:
            out["temperature_c"] = round(float(out["temperature_c"]) + self.offset_c, 2)
        # Pinned values let a demo drive a RuleChain or an automation rule
        # deterministically ("hold the temperature at 33 °C").
        for key, value in self.force.items():
            if key in out:
                out[key] = value
        return out

    def clear(self) -> None:
        self.stuck = False
        self.dropout = False
        self.offset_c = 0.0
        self.force.clear()
        self._held = None

    def active(self) -> dict[str, object]:
        return {
            "stuck": self.stuck,
            "dropout": self.dropout,
            "offset_c": self.offset_c,
            "forced": dict(self.force),
        }
