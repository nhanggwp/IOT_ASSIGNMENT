"""Synthetic telemetry generator for training and evaluating the detector.

Real labelled smart-home anomalies do not exist before the hardware is on a
desk, so the pipeline is developed against a simulator whose *generative
process is known*. That makes the evaluation meaningful in a narrow sense --
it measures whether the model recovers faults we deliberately injected -- and
meaningless as a claim about real rooms. ``TEST_RESULTS.md`` states this
distinction explicitly; do not quote these numbers as field performance.

Normal behaviour models a day in a room in Ho Chi Minh City: a diurnal
temperature swing, anti-correlated humidity, a daylight curve, and motion that
is far more likely when someone is awake.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

SAMPLE_PERIOD_S = 30

ANOMALY_KINDS = ("spike", "flatline", "impossible_humidity", "sensor_dropout", "heat_event")


@dataclass
class GeneratorConfig:
    days: float = 7.0
    period_s: int = SAMPLE_PERIOD_S
    base_temp_c: float = 28.0
    diurnal_amplitude_c: float = 3.5
    base_humidity_pct: float = 70.0
    noise_temp: float = 0.25
    noise_humidity: float = 1.2
    anomaly_rate: float = 0.015
    seed: int = 1337


def _daylight(hour: float) -> float:
    """0..1 daylight curve peaking at 13:00, zero at night."""
    if hour < 5.8 or hour > 18.4:
        return 0.0
    return max(0.0, math.sin(math.pi * (hour - 5.8) / (18.4 - 5.8)))


def generate(
    cfg: GeneratorConfig | None = None,
) -> tuple[list[dict[str, float]], np.ndarray]:
    """Return ``(samples, labels)`` where label 1 marks an injected anomaly."""
    samples, labels, _ = generate_labelled(cfg)
    return samples, labels


def generate_labelled(
    cfg: GeneratorConfig | None = None,
) -> tuple[list[dict[str, float]], np.ndarray, list[str]]:
    """As :func:`generate`, plus the fault kind per sample ("" when normal).

    The per-sample kind is what makes a *per-fault-type* recall breakdown
    possible, which is far more actionable than one aggregate number: it says
    which physical failure the detector is blind to.
    """
    cfg = cfg or GeneratorConfig()
    rng = np.random.default_rng(cfg.seed)
    n = int(cfg.days * 24 * 3600 / cfg.period_s)

    samples: list[dict[str, float]] = []
    labels = np.zeros(n, dtype=int)
    kinds: list[str] = [""] * n

    flatline_left = 0
    flat_values: tuple[float, float] | None = None

    for i in range(n):
        hour = (i * cfg.period_s / 3600.0) % 24.0
        day_frac = _daylight(hour)

        temp = (
            cfg.base_temp_c
            + cfg.diurnal_amplitude_c * math.sin(2 * math.pi * (hour - 9) / 24.0)
            + 1.2 * day_frac
            + rng.normal(0, cfg.noise_temp)
        )
        humidity = float(
            np.clip(
                cfg.base_humidity_pct - 1.8 * (temp - cfg.base_temp_c) + rng.normal(0, cfg.noise_humidity),
                25.0, 99.0,
            )
        )
        light = float(np.clip(day_frac * 3600 + rng.normal(0, 60) + (120 if 18.4 < hour < 22.5 else 0), 0, 4095))
        awake = 6.5 <= hour <= 23.0
        motion = bool(rng.random() < (0.22 if awake else 0.02))

        # --- continue an in-progress flatline fault ---
        if flatline_left > 0 and flat_values is not None:
            temp, humidity = flat_values
            flatline_left -= 1
            labels[i] = 1
            kinds[i] = "flatline"

        # --- inject a new fault ---
        elif rng.random() < cfg.anomaly_rate:
            kind = ANOMALY_KINDS[int(rng.integers(0, len(ANOMALY_KINDS)))]
            labels[i] = 1
            kinds[i] = kind
            if kind == "spike":
                temp += rng.choice([-1, 1]) * rng.uniform(9, 18)
            elif kind == "flatline":
                flatline_left = int(rng.integers(6, 20))
                flat_values = (temp, humidity)
            elif kind == "impossible_humidity":
                humidity = float(rng.choice([rng.uniform(1, 8), rng.uniform(99.5, 100)]))
            elif kind == "sensor_dropout":
                temp, humidity, light = 0.0, 0.0, 0.0
            elif kind == "heat_event":
                temp += rng.uniform(6, 10)
                humidity = max(15.0, humidity - rng.uniform(18, 30))

        samples.append(
            {
                "temperature_c": round(float(temp), 2),
                "humidity_pct": round(float(humidity), 2),
                "light_raw": int(light),
                "motion": motion,
                "ts": i * cfg.period_s * 1000,
            }
        )

    return samples, labels, kinds
