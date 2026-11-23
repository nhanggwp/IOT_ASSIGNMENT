"""Anomaly-detection pipeline tests.

These cover the parts that must hold for the detector to be trustworthy:
feature engineering during warm-up, reproducibility of training, the
round-trip through joblib, the operating thresholds, and -- most importantly --
that the detector catches each fault kind it claims to catch. A stuck sensor is
the case that a plain Isolation Forest misses entirely (its deltas sit at the
dense centre of the normal distribution), so the run-length features and the
deterministic rule guard are tested explicitly.

Scores here are measured on SYNTHETIC data from dataset.py. They say the
pipeline behaves as designed; they are not a claim about real DHT20 hardware.
See docs/TEST_RESULTS.md.
"""

from __future__ import annotations

import numpy as np
import pytest
from homepilot_ai.anomaly import FEATURE_NAMES, MIN_HISTORY, FeatureState, build_matrix
from homepilot_ai.anomaly.dataset import ANOMALY_KINDS, GeneratorConfig, generate, generate_labelled
from homepilot_ai.anomaly.detector import (
    MODEL_FORMAT_VERSION,
    AnomalyDetector,
    PlausibilityLimits,
    score_matrix,
)
from homepilot_ai.anomaly.train import train
from homepilot_contracts import SensorReadings


def reading(temp=28.0, hum=60.0, light=2000, motion=False) -> SensorReadings:
    return SensorReadings(
        temperature_c=temp, humidity_pct=hum, light_raw=light, motion=motion
    )


def push(state: FeatureState, temp=28.0, hum=60.0, light=2000, motion=False):
    """FeatureState takes bare floats; the detector adapts SensorReadings to it."""
    return state.update(temperature_c=temp, humidity_pct=hum, light_raw=light, motion=motion)


def flagged(detector, r: SensorReadings) -> bool:
    """score() returns an event for every scorable sample; is_anomaly is the verdict."""
    ev = detector.score(r)
    return ev is not None and ev.is_anomaly


def first_flag(detector, r: SensorReadings, times: int = 1):
    for _ in range(times):
        ev = detector.score(r)
        if ev is not None and ev.is_anomaly:
            return ev
    return None


@pytest.fixture(scope="module")
def trained_bundle():
    samples = generate(GeneratorConfig(days=1.5, seed=7))[0]
    return train(samples, seed=7, source="test-synthetic")


@pytest.fixture
def detector(trained_bundle, tmp_path):
    import joblib

    path = tmp_path / "model.joblib"
    joblib.dump(trained_bundle, path)
    det = AnomalyDetector(model_path=path)
    assert det.ready
    return det


# --------------------------------------------------------------------------- #
class TestFeatureEngineering:
    def test_feature_names_are_stable_and_unique(self):
        assert len(FEATURE_NAMES) == len(set(FEATURE_NAMES))
        assert "temp_repeat_run" in FEATURE_NAMES, "run-length features catch stuck sensors"
        assert "humidity_repeat_run" in FEATURE_NAMES

    def test_warmup_returns_nothing(self):
        """Rolling features are meaningless until there is history."""
        state = FeatureState()
        produced = [push(state) for _ in range(MIN_HISTORY - 1)]
        assert all(v is None for v in produced)

    def test_features_appear_after_warmup(self):
        state = FeatureState()
        vec = None
        for i in range(MIN_HISTORY + 2):
            vec = push(state, temp=28 + i * 0.1)
        assert vec is not None
        assert len(vec) == len(FEATURE_NAMES)
        assert all(np.isfinite(v) for v in vec)

    def test_repeat_run_counts_identical_readings(self):
        """The signal that distinguishes a stuck sensor from a quiet room."""
        state = FeatureState()
        for _ in range(12):
            vec = push(state, temp=28.0, hum=60.0)
        idx = FEATURE_NAMES.index("temp_repeat_run")
        assert vec[idx] >= 6, "an unchanging reading must accumulate a long run"

    def test_repeat_run_resets_when_the_value_moves(self):
        state = FeatureState()
        for _ in range(10):
            push(state, temp=28.0)
        vec = push(state, temp=29.4)
        idx = FEATURE_NAMES.index("temp_repeat_run")
        assert vec[idx] <= 1, "a real change must reset the run length"

    def test_dew_point_is_physically_sensible(self):
        """Dew point must be at or below the air temperature."""
        state = FeatureState()
        for _ in range(MIN_HISTORY + 1):
            vec = push(state, temp=30.0, hum=55.0)
        t = vec[FEATURE_NAMES.index("temperature_c")]
        dp = vec[FEATURE_NAMES.index("dew_point_c")]
        assert dp < t
        assert 18 < dp < 22, f"dew point for 30C/55% should be ~20C, got {dp}"

    def test_build_matrix_drops_warmup_rows(self):
        samples = generate(GeneratorConfig(days=0.2, seed=1))[0]
        X, idx = build_matrix(samples)
        assert X.shape[0] == len(idx)
        assert X.shape[0] < len(samples), "warm-up rows must be excluded"
        assert X.shape[1] == len(FEATURE_NAMES)
        assert np.isfinite(X).all()

    def test_missing_metrics_do_not_crash_the_pipeline(self):
        """A half-broken node still reports what it knows."""
        state = FeatureState()
        for _ in range(MIN_HISTORY + 2):
            vec = push(state, light=0, motion=False)
        assert vec is not None and all(np.isfinite(v) for v in vec)

    def test_detector_skips_rows_missing_a_metric(self, detector):
        """The forest was trained on complete rows, so a partial one is not scored."""
        assert detector.score(SensorReadings(temperature_c=28.0)) is None
        assert detector.score(SensorReadings(humidity_pct=60.0)) is None


class TestDatasetGenerator:
    def test_is_reproducible(self):
        a = generate(GeneratorConfig(days=0.2, seed=99))[0]
        b = generate(GeneratorConfig(days=0.2, seed=99))[0]
        assert [s["temperature_c"] for s in a] == [s["temperature_c"] for s in b]

    def test_different_seeds_differ(self):
        a = generate(GeneratorConfig(days=0.2, seed=1))[0]
        b = generate(GeneratorConfig(days=0.2, seed=2))[0]
        assert [s["temperature_c"] for s in a] != [s["temperature_c"] for s in b]

    def test_normal_data_is_physically_plausible(self):
        """The unlabelled baseline must look like a real room.

        Filtered to label 0: generate() deliberately injects dropouts that
        report 0.0, so the full stream is *meant* to contain impossible values.
        """
        samples, labels, _ = generate_labelled(GeneratorConfig(days=1.0, seed=5))
        normal = [s for s, lab in zip(samples, labels) if not lab]
        temps = [s["temperature_c"] for s in normal]
        hums = [s["humidity_pct"] for s in normal]
        assert 15 < min(temps) and max(temps) < 45, f"{min(temps)}..{max(temps)}"
        assert 20 < min(hums) and max(hums) <= 100, f"{min(hums)}..{max(hums)}"

    def test_injected_dropouts_really_are_impossible_values(self):
        """Confirms the fault injection is doing something a detector could catch."""
        samples, labels, kinds = generate_labelled(GeneratorConfig(days=2.0, seed=5))
        dropouts = [s for s, k in zip(samples, kinds) if k == "sensor_dropout"]
        assert dropouts, "no dropouts were injected"
        assert all(s["temperature_c"] == 0.0 or s["humidity_pct"] == 0.0 for s in dropouts)

    def test_labelled_set_covers_every_fault_kind(self):
        _samples, labels, kinds = generate_labelled(GeneratorConfig(days=3.0, seed=11))
        present = {k for k in kinds if k}
        assert present == set(ANOMALY_KINDS), f"missing fault kinds: {set(ANOMALY_KINDS) - present}"
        assert 0 < sum(labels) < len(labels), "need both normal and anomalous samples"

    def test_labels_align_with_kinds(self):
        _samples, labels, kinds = generate_labelled(GeneratorConfig(days=1.0, seed=3))
        for label, kind in zip(labels, kinds):
            assert bool(label) == bool(kind), "a labelled anomaly must name its kind"


class TestTraining:
    def test_is_reproducible_for_a_fixed_seed(self):
        samples = generate(GeneratorConfig(days=0.5, seed=4))[0]
        a = train(samples, seed=42)
        b = train(samples, seed=42)
        Xa, _ = build_matrix(samples)
        sa, _ = score_matrix(a["model"], a["scaler"], Xa)
        sb, _ = score_matrix(b["model"], b["scaler"], Xa)
        np.testing.assert_allclose(sa, sb)

    def test_refuses_to_train_on_too_little_data(self):
        """Better to fail loudly than ship a model fitted on nothing."""
        with pytest.raises(ValueError, match="at least 50"):
            train(generate(GeneratorConfig(days=0.005, seed=1))[0])

    def test_bundle_records_provenance(self):
        bundle = train(generate(GeneratorConfig(days=0.4, seed=8))[0], seed=8, source="unit-test")
        meta = bundle["meta"]
        assert bundle["format"] == MODEL_FORMAT_VERSION
        assert meta["source"] == "unit-test"
        assert meta["seed"] == 8
        assert meta["n_features"] == len(FEATURE_NAMES)
        assert bundle["feature_names"] == FEATURE_NAMES

    def test_feature_names_are_persisted_for_drift_detection(self, trained_bundle):
        """A model trained on different features must be detectable at load."""
        assert trained_bundle["feature_names"] == FEATURE_NAMES


class TestDetectorLoading:
    def test_without_a_model_the_stage_is_skipped_not_fatal(self):
        det = AnomalyDetector()
        assert det.ready is False
        for _ in range(20):
            assert det.score(reading()) is None

    def test_missing_file_is_handled(self, tmp_path):
        det = AnomalyDetector()
        assert det.load(tmp_path / "nope.joblib") is False
        assert det.ready is False

    def test_corrupt_file_is_handled(self, tmp_path):
        bad = tmp_path / "bad.joblib"
        bad.write_bytes(b"not a joblib file at all")
        det = AnomalyDetector()
        assert det.load(bad) is False
        assert det.ready is False

    def test_stale_format_is_rejected(self, trained_bundle, tmp_path):
        """An old bundle must be refused, not silently mis-scored."""
        import copy

        import joblib

        stale = copy.deepcopy(trained_bundle)
        stale["format"] = MODEL_FORMAT_VERSION - 1
        path = tmp_path / "stale.joblib"
        joblib.dump(stale, path)
        det = AnomalyDetector()
        assert det.load(path) is False

    def test_meta_is_exposed_for_the_dashboard(self, detector):
        meta = detector.meta
        assert meta["n_samples"] > 0
        assert meta["source"] == "test-synthetic"


class TestDetection:
    def test_warmup_is_skipped(self, detector):
        assert detector.score(reading()) is None
        assert detector.warming_up is True

    def test_steady_normal_room_is_quiet(self, detector):
        """A boring room must not produce a stream of false alarms."""
        rng = np.random.default_rng(0)
        events = []
        for i in range(200):
            r = reading(
                temp=28 + rng.normal(0, 0.25),
                hum=60 + rng.normal(0, 1.0),
                light=int(2000 + rng.normal(0, 120)),
            )
            if flagged(detector, r):
                events.append(r)
        rate = len(events) / 200
        assert rate < 0.15, f"false-alarm rate {rate:.1%} on a steady room is too high"

    def test_impossible_humidity_is_always_caught(self, detector):
        """A deterministic physical bound; the forest is not consulted."""
        for _ in range(MIN_HISTORY + 3):
            detector.score(reading())
        ev = detector.score(reading(hum=4.0))
        assert ev is not None and ev.is_anomaly
        assert "ẩm" in ev.reason.lower() or "humidity" in ev.reason.lower()

    def test_impossible_temperature_is_always_caught(self, detector):
        for _ in range(MIN_HISTORY + 3):
            detector.score(reading())
        ev = detector.score(reading(temp=78.0))
        assert ev is not None and ev.is_anomaly

    def test_stuck_sensor_is_caught(self, detector):
        """The case a bare Isolation Forest misses -- see the module docstring."""
        ev = first_flag(detector, reading(temp=28.0, hum=60.0, light=2000), times=60)
        assert ev is not None, "an identical reading repeated 60x must be flagged"
        assert "đứng yên" in ev.reason, f"expected a stuck-sensor reason, got {ev.reason!r}"

    def test_a_quiet_night_is_not_mistaken_for_a_stuck_sensor(self, detector):
        """Low variance alone is not a fault: readings must actually be identical."""
        rng = np.random.default_rng(7)
        flags = 0
        for _ in range(80):
            r = reading(temp=26 + rng.normal(0, 0.05), hum=70 + rng.normal(0, 0.08), light=0)
            if flagged(detector, r):
                flags += 1
        assert flags < 20, f"a quiet but live room was flagged {flags}/80 times"

    def test_sudden_spike_is_caught(self, detector):
        for _ in range(30):
            detector.score(reading(temp=28.0, hum=60.0))
        assert flagged(detector, reading(temp=43.0, hum=60.0))

    def test_event_carries_actionable_detail(self, detector):
        for _ in range(30):
            detector.score(reading())
        ev = detector.score(reading(hum=2.0))
        assert ev is not None and ev.is_anomaly
        assert ev.severity in {"warning", "critical"}
        assert ev.reason, "an alert with no reason is not actionable"
        assert set(ev.features) == set(FEATURE_NAMES), "the alert must carry its evidence"

    def test_reset_clears_rolling_state(self, detector):
        for _ in range(30):
            detector.score(reading())
        assert detector.warming_up is False
        detector.reset_state()
        assert detector.warming_up is True

    def test_stats_are_counted(self, detector):
        for _ in range(40):
            detector.score(reading())
        s = detector.stats()
        assert s["samples_scored"] > 0
        assert s["warmup_skipped"] > 0
        assert s["ready"] is True


class TestPlausibilityLimits:
    def test_bounds_are_physical_for_an_indoor_room(self):
        lim = PlausibilityLimits()
        assert lim.temp_min_c < 15 < lim.temp_max_c
        assert lim.humidity_min_pct < 50 < lim.humidity_max_pct
        assert lim.light_max_raw == 4095, "a 12-bit ADC cannot exceed 4095"

    @pytest.mark.parametrize("temp,hum,flagged", [
        (28.0, 60.0, False), (28.0, 3.0, True), (28.0, 99.5, True),
        (-5.0, 60.0, True), (70.0, 60.0, True), (5.1, 60.0, False),
    ])
    def test_check_flags_out_of_range_values(self, temp, hum, flagged):
        reason = PlausibilityLimits().check(
            temperature_c=temp, humidity_pct=hum, light_raw=2000, temp_dev=0.0, stuck_run=0,
        )
        assert (reason is not None) is flagged, f"{temp}C/{hum}% -> {reason}"


@pytest.mark.slow
class TestMeasuredQuality:
    """Measured on synthetic data. Guards against regressions, not a hardware claim."""

    def test_recall_covers_every_fault_kind(self, detector):
        samples, labels, kinds = generate_labelled(GeneratorConfig(days=2.0, seed=21))
        detector.reset_state()
        caught: dict[str, list[bool]] = {k: [] for k in ANOMALY_KINDS}
        for sample, label, kind in zip(samples, labels, kinds):
            ev = detector.score(SensorReadings(**{
                k: v for k, v in sample.items() if k in SensorReadings.model_fields
            }))
            if label and kind:
                caught[kind].append(ev is not None and ev.is_anomaly)

        report = {k: (sum(v) / len(v) if v else None) for k, v in caught.items()}
        print("\nrecall by fault kind (synthetic):", report)
        for kind, recall in report.items():
            if recall is None:
                continue
            assert recall > 0.25, f"{kind}: recall {recall:.0%} is too low to be useful"

    def test_roc_auc_beats_chance_by_a_wide_margin(self, trained_bundle):
        from sklearn.metrics import roc_auc_score

        samples, labels, _ = generate_labelled(GeneratorConfig(days=2.0, seed=22))
        X, idx = build_matrix(samples)
        scores, _ = score_matrix(trained_bundle["model"], trained_bundle["scaler"], X)
        y = np.array([labels[i] for i in idx])
        if y.sum() == 0 or y.sum() == len(y):
            pytest.skip("degenerate label set")
        auc = roc_auc_score(y, -scores)
        print(f"\nforest-only ROC-AUC (synthetic): {auc:.4f}")
        assert auc > 0.80, f"ROC-AUC {auc:.3f} -- the forest has stopped separating faults"
