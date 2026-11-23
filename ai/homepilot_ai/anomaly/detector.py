"""Isolation Forest anomaly detection over live gateway telemetry.

Why Isolation Forest
--------------------
The gateway has no labelled faults at install time, so the detector must be
unsupervised. Isolation Forest fits that: it needs no distance metric (our
features are on wildly different scales before standardisation), trains in
well under a second on a week of 30-second samples, scores a single row in
microseconds, and -- unlike a density estimate -- degrades gracefully when the
training set is small.

A ``StandardScaler`` is fitted alongside and stored in the same artefact, so
inference can never apply the forest to unscaled input.

Rule guard
----------
A purely statistical score is a poor explanation for an end user. Every sample
is therefore also checked against physical plausibility limits, and a
violation is reported as an anomaly with a human-readable reason *regardless*
of the forest's opinion. The forest catches the subtle drift; the guard
catches the obvious fault and gives the dashboard something to display.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from homepilot_contracts import AnomalyEvent, SensorReadings, now_ms

from .features import FEATURE_NAMES, STUCK_RUN_SAMPLES, FeatureState

log = logging.getLogger(__name__)

MODEL_FORMAT_VERSION = 4


@dataclass(frozen=True)
class PlausibilityLimits:
    """Hard physical bounds for a DHT20 + LDR indoors."""

    temp_min_c: float = 5.0
    temp_max_c: float = 50.0
    humidity_min_pct: float = 12.0
    humidity_max_pct: float = 98.0
    max_temp_dev_c: float = 6.0
    light_max_raw: int = 4095
    stuck_run_samples: int = STUCK_RUN_SAMPLES

    def check(
        self,
        *,
        temperature_c: float,
        humidity_pct: float,
        light_raw: float,
        temp_dev: float | None = None,
        stuck_run: int = 0,
    ) -> str | None:
        """Return a human-readable reason when a sample is physically implausible.

        ``temp_dev`` is the departure from the recent *median*, not from the
        previous sample: comparing consecutive samples flags a spike twice --
        once when it appears and once when the sensor recovers -- and the
        second of those is a false alarm on a good reading.
        """
        if not (self.temp_min_c <= temperature_c <= self.temp_max_c):
            return (
                f"nhiệt độ {temperature_c:.1f}°C ngoài dải hợp lý "
                f"({self.temp_min_c:.0f}–{self.temp_max_c:.0f}°C)"
            )
        if not (self.humidity_min_pct <= humidity_pct <= self.humidity_max_pct):
            return (
                f"độ ẩm {humidity_pct:.1f}% ngoài dải hợp lý "
                f"({self.humidity_min_pct:.0f}–{self.humidity_max_pct:.0f}%)"
            )
        if temp_dev is not None and abs(temp_dev) > self.max_temp_dev_c:
            return f"nhiệt độ lệch {temp_dev:+.1f}°C so với mức gần đây"
        if light_raw > self.light_max_raw:
            return f"cảm biến ánh sáng vượt thang đo ({light_raw:.0f} > {self.light_max_raw})"
        if stuck_run >= self.stuck_run_samples:
            # A DHT20 reporting a bit-identical value many times over is stuck
            # or disconnected; this is a certainty, not a statistical guess.
            return f"cảm biến đứng yên: {stuck_run + 1} mẫu liên tiếp không đổi"
        return None


@dataclass
class AnomalyDetector:
    """Loads a trained forest and scores live samples.

    Safe to construct without a model file: :attr:`ready` stays ``False`` and
    :meth:`score` returns ``None``, so the telemetry pipeline simply skips the
    stage instead of failing.
    """

    model_path: Path | None = None
    limits: PlausibilityLimits = field(default_factory=PlausibilityLimits)
    warn_threshold: float = 0.0
    critical_threshold: float = -0.15

    _model: Any = field(default=None, init=False, repr=False)
    _scaler: Any = field(default=None, init=False, repr=False)
    _meta: dict[str, Any] = field(default_factory=dict, init=False)
    _state: FeatureState = field(default_factory=FeatureState, init=False)
    _scored: int = field(default=0, init=False)
    _flagged: int = field(default=0, init=False)
    _warmup_skipped: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        if self.model_path:
            self.load(self.model_path)

    # ------------------------------------------------------------- model --
    def load(self, path: Path | str) -> bool:
        p = Path(path)
        if not p.exists():
            log.warning("anomaly: no model at %s -- detector disabled until trained", p)
            return False
        try:
            bundle = joblib.load(p)
            if bundle.get("format") != MODEL_FORMAT_VERSION:
                log.warning(
                    "anomaly: model format %s != expected %s; retrain with "
                    "`python -m homepilot_ai.anomaly.train`",
                    bundle.get("format"), MODEL_FORMAT_VERSION,
                )
                return False
            if tuple(bundle.get("feature_names", ())) != FEATURE_NAMES:
                log.error("anomaly: model feature names do not match this code; refusing to load")
                return False
            self._model = bundle["model"]
            self._scaler = bundle["scaler"]
            self._meta = bundle.get("meta", {})
            self.model_path = p
            log.info(
                "anomaly: loaded Isolation Forest from %s (trained on %s samples)",
                p, self._meta.get("n_samples", "?"),
            )
            return True
        except Exception:
            log.exception("anomaly: failed to load model at %s", p)
            return False

    @property
    def ready(self) -> bool:
        return self._model is not None and self._scaler is not None

    @property
    def meta(self) -> dict[str, Any]:
        return dict(self._meta)

    def reset_state(self) -> None:
        """Clear the rolling window; the detector warms up again from scratch."""
        self._state.reset()

    @property
    def warming_up(self) -> bool:
        """True while the rolling window still has too little history to score."""
        return not self._state.warm

    # ------------------------------------------------------------- score --
    def score(self, readings: SensorReadings) -> AnomalyEvent | None:
        """Score one live sample. Returns ``None`` when it cannot be scored."""
        if not self.ready:
            return None
        if readings.temperature_c is None or readings.humidity_pct is None:
            return None  # the forest was trained on complete rows

        median_before = self._state.temp_median()
        row = self._state.update(
            temperature_c=readings.temperature_c,
            humidity_pct=readings.humidity_pct,
            light_raw=float(readings.light_raw if readings.light_raw is not None else 0),
            motion=bool(readings.motion),
        )
        if row is None:
            # Still filling the rolling window; scoring now would compare the
            # sample against a half-empty history and manufacture alerts.
            self._warmup_skipped += 1
            return None
        self._scored += 1

        x = self._scaler.transform(row.reshape(1, -1))
        raw_score = float(self._model.decision_function(x)[0])
        forest_flag = bool(self._model.predict(x)[0] == -1)

        temp_dev = None if median_before is None else readings.temperature_c - median_before
        guard = self.limits.check(
            temperature_c=readings.temperature_c,
            humidity_pct=readings.humidity_pct,
            light_raw=float(readings.light_raw or 0),
            temp_dev=temp_dev,
            stuck_run=self._state.stuck_run,
        )

        is_anomaly = forest_flag or guard is not None
        if is_anomaly:
            self._flagged += 1

        if guard is not None:
            reason, severity = guard, "critical"
        elif forest_flag:
            reason = f"mẫu bất thường so với lịch sử (score {raw_score:.3f})"
            severity = "critical" if raw_score <= self.critical_threshold else "warning"
        else:
            reason, severity = "", "info"

        return AnomalyEvent(
            device_id="unknown",  # filled in by the telemetry pipeline
            ts=now_ms(),
            score=raw_score,
            is_anomaly=is_anomaly,
            severity=severity,  # type: ignore[arg-type]
            features=dict(zip(FEATURE_NAMES, (round(float(v), 4) for v in row), strict=True)),
            reason=reason,
        )

    def stats(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "model_path": str(self.model_path) if self.model_path else None,
            "samples_scored": self._scored,
            "samples_flagged": self._flagged,
            "warmup_skipped": self._warmup_skipped,
            "warming_up": self.warming_up,
            "window_filled": self._state.filled,
            "meta": self._meta,
        }


def score_matrix(model: Any, scaler: Any, X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Batch scoring used by the evaluation script: ``(scores, predicted_labels)``."""
    Xs = scaler.transform(X)
    return model.decision_function(Xs), (model.predict(Xs) == -1).astype(int)
