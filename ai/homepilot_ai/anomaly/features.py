"""Feature engineering for the smart-home anomaly detector.

A raw sample is four numbers, which is not enough for an unsupervised model to
tell "hot afternoon" from "sensor stuck at 29.4 °C". Three additions carry the
signal:

* **Derived physics** -- the dew point couples temperature and humidity, so an
  implausible *pair* (30 °C at 5 % RH) stands out even when each value is
  individually in range.

* **Deviation from a rolling median** -- not from the previous sample. A
  one-sample spike deviates from the local median once; a consecutive-sample
  delta instead fires twice (on the spike and on the recovery), half of which
  is a false alarm on a perfectly good reading.

* **Run length of unchanged readings** -- this is what makes a *flatline*
  fault detectable at all. A stuck sensor repeats one value, so its deltas sit
  at zero: the dense centre of the normal distribution, which an Isolation
  Forest can never isolate. Rolling *spread* is not enough either -- a quiet
  night is genuinely low-variance, so "small" is not rare. Counting
  consecutive identical samples converts the fault into a large value in the
  right tail, where isolation works, and measured per-kind recall on the
  synthetic benchmark goes from 0.00 to ~1.0 for this fault.

* **Rolling standard deviation** -- retained for graded drift (a sensor
  becoming noisy) that the run-length counter does not see.

Because the last two need history, the first :data:`MIN_HISTORY` samples after
a restart produce no feature row at all -- the detector reports "warming up"
rather than scoring against a half-filled window.

Feature order is fixed by :data:`FEATURE_NAMES` and shared by training and
inference, so a stored model can never be fed columns in a different order.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

import numpy as np

FEATURE_NAMES: tuple[str, ...] = (
    "temperature_c",
    "humidity_pct",
    "light_norm",
    "motion",
    "dew_point_c",
    "temp_dev",
    "humidity_dev",
    "light_dev",
    "temp_rollstd",
    "humidity_rollstd",
    "temp_repeat_run",
    "humidity_repeat_run",
)

LIGHT_FULL_SCALE = 4095.0  # 12-bit ESP32 ADC
WINDOW = 7                 # ~3.5 min at the 30 s telemetry period
MIN_HISTORY = 4            # samples required before a row can be emitted
REPEAT_EPSILON = 0.01      # |delta| below this counts as "the same reading"
STUCK_RUN_SAMPLES = 6      # consecutive repeats that make a stuck sensor certain


def dew_point_c(temp_c: float, humidity_pct: float) -> float:
    """Magnus-Tetens dew point. Clamps non-physical humidity instead of raising."""
    rh = min(max(humidity_pct, 1.0), 100.0)
    a, b = 17.27, 237.7
    alpha = (a * temp_c) / (b + temp_c) + math.log(rh / 100.0)
    denom = a - alpha
    if abs(denom) < 1e-9:
        return -60.0
    return (b * alpha) / denom


@dataclass
class FeatureState:
    """Rolling history for one telemetry stream.

    Instances are stateful and not thread-safe; the gateway keeps exactly one,
    owned by the detector, and the training code keeps one per pass.
    """

    window: int = WINDOW
    min_history: int = MIN_HISTORY
    _temp: deque[float] = field(default_factory=lambda: deque(maxlen=WINDOW), init=False)
    _hum: deque[float] = field(default_factory=lambda: deque(maxlen=WINDOW), init=False)
    _light: deque[float] = field(default_factory=lambda: deque(maxlen=WINDOW), init=False)
    _temp_run: int = field(default=0, init=False)
    _hum_run: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self._temp = deque(maxlen=self.window)
        self._hum = deque(maxlen=self.window)
        self._light = deque(maxlen=self.window)

    @property
    def filled(self) -> int:
        return len(self._temp)

    @property
    def warm(self) -> bool:
        """True once enough history exists for the rolling features to mean anything."""
        return len(self._temp) >= self.min_history

    def reset(self) -> None:
        self._temp.clear()
        self._hum.clear()
        self._light.clear()
        self._temp_run = 0
        self._hum_run = 0

    @property
    def stuck_run(self) -> int:
        """Longest current run of unchanged temperature or humidity readings."""
        return max(self._temp_run, self._hum_run)

    def temp_median(self) -> float | None:
        return float(np.median(self._temp)) if self._temp else None

    def update(
        self, *, temperature_c: float, humidity_pct: float, light_raw: float, motion: bool
    ) -> np.ndarray | None:
        """Push a sample and return its feature row, or ``None`` while warming up.

        The deviation and spread features are computed against the window
        *before* this sample is appended, so a sample is never compared with
        itself -- otherwise a spike would partly mask its own deviation.
        """
        light_norm = float(np.clip(light_raw / LIGHT_FULL_SCALE, 0.0, 1.0))

        # Run length is updated against the immediately preceding sample.
        if self._temp and abs(temperature_c - self._temp[-1]) < REPEAT_EPSILON:
            self._temp_run += 1
        else:
            self._temp_run = 0
        if self._hum and abs(humidity_pct - self._hum[-1]) < REPEAT_EPSILON:
            self._hum_run += 1
        else:
            self._hum_run = 0

        if self.warm:
            t_med = float(np.median(self._temp))
            h_med = float(np.median(self._hum))
            l_med = float(np.median(self._light))
            temp_dev = temperature_c - t_med
            hum_dev = humidity_pct - h_med
            light_dev = light_norm - l_med
            # Spread of the window including the new sample: a stuck sensor
            # drives this to ~0, a spike drives it up.
            temp_std = float(np.std(list(self._temp) + [temperature_c]))
            hum_std = float(np.std(list(self._hum) + [humidity_pct]))
            row: np.ndarray | None = np.array(
                [
                    temperature_c, humidity_pct, light_norm, 1.0 if motion else 0.0,
                    dew_point_c(temperature_c, humidity_pct),
                    temp_dev, hum_dev, light_dev, temp_std, hum_std,
                    float(self._temp_run), float(self._hum_run),
                ],
                dtype=np.float64,
            )
        else:
            row = None

        self._temp.append(temperature_c)
        self._hum.append(humidity_pct)
        self._light.append(light_norm)
        return row


def build_matrix(rows: list[dict[str, float]]) -> tuple[np.ndarray, np.ndarray]:
    """Build a feature matrix from time-ordered samples.

    Returns ``(X, idx)`` where ``idx`` holds the index in ``rows`` that produced
    each feature row. Warm-up samples are absent from both, so callers aligning
    labels must index them with ``idx`` rather than assuming a 1:1 mapping.
    """
    state = FeatureState()
    feats: list[np.ndarray] = []
    idx: list[int] = []
    for i, r in enumerate(rows):
        row = state.update(
            temperature_c=float(r["temperature_c"]),
            humidity_pct=float(r["humidity_pct"]),
            light_raw=float(r.get("light_raw", 0) or 0),
            motion=bool(r.get("motion", False)),
        )
        if row is not None:
            feats.append(row)
            idx.append(i)
    X = np.vstack(feats) if feats else np.empty((0, len(FEATURE_NAMES)))
    return X, np.asarray(idx, dtype=int)
