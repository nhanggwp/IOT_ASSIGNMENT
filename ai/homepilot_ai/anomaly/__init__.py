"""Lightweight anomaly detection for HomePilot gateway telemetry (T09)."""

from .detector import AnomalyDetector, PlausibilityLimits
from .features import FEATURE_NAMES, MIN_HISTORY, WINDOW, FeatureState, build_matrix, dew_point_c

__all__ = [
    "FEATURE_NAMES",
    "MIN_HISTORY",
    "WINDOW",
    "AnomalyDetector",
    "FeatureState",
    "PlausibilityLimits",
    "build_matrix",
    "dew_point_c",
]
