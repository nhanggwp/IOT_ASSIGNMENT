"""Evaluate the detector against labelled synthetic faults.

    python -m homepilot_ai.anomaly.evaluate

Reports precision, recall and F1 for the *anomaly* class. The labels come from
``dataset.generate`` -- i.e. we know exactly which samples were corrupted.

**These numbers describe recovery of synthetic, deliberately-injected faults
on a held-out split. They are not a measurement of real-world performance**
and must not be presented as such; real figures require labelled incidents
from the deployed hardware.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import joblib
import numpy as np
from sklearn.metrics import confusion_matrix, precision_recall_fscore_support, roc_auc_score

from .dataset import ANOMALY_KINDS, GeneratorConfig, generate, generate_labelled
from .detector import PlausibilityLimits
from .features import FeatureState, build_matrix
from .train import DEFAULT_MODEL_PATH, train

log = logging.getLogger("homepilot.anomaly.eval")


def _guard_flags(samples: list[dict], idx: np.ndarray, limits: PlausibilityLimits) -> np.ndarray:
    """Replicate the detector's rule guard over a batch.

    Mirrors :meth:`AnomalyDetector.score` exactly: the rolling window is
    advanced over *every* sample, but a flag is only emitted for the samples
    that also produced a feature row, so the result lines up with ``X``.
    """
    state = FeatureState()
    flags: list[int] = []
    for s in samples:
        t = float(s["temperature_c"])
        median_before = state.temp_median()
        warm_before = state.warm
        state.update(
            temperature_c=t,
            humidity_pct=float(s["humidity_pct"]),
            light_raw=float(s["light_raw"]),
            motion=bool(s.get("motion", False)),
        )
        if not warm_before:
            continue
        dev = None if median_before is None else t - median_before
        run = state.stuck_run
        flags.append(
            1
            if limits.check(
                temperature_c=t,
                humidity_pct=float(s["humidity_pct"]),
                light_raw=float(s["light_raw"]),
                temp_dev=dev,
                stuck_run=run,
            )
            else 0
        )
    out = np.asarray(flags, dtype=int)
    assert out.shape[0] == idx.shape[0], "guard flags must align with the feature matrix"
    return out


def evaluate(
    *, days: float = 7.0, seed: int = 42, eval_seed: int = 99, model_path: Path | None = None
) -> dict:
    """Train on one synthetic stream, evaluate on an independently-seeded one."""
    train_samples, _ = generate(GeneratorConfig(days=days, seed=seed))
    if model_path and Path(model_path).exists():
        bundle = joblib.load(model_path)
        log.info("evaluating existing model %s", model_path)
    else:
        bundle = train(train_samples, seed=seed, source=f"synthetic:{days}d")
        log.info("trained a fresh model for evaluation")

    test_samples, y_all, kinds_all = generate_labelled(
        GeneratorConfig(days=max(2.0, days / 2), seed=eval_seed)
    )
    X, idx = build_matrix(test_samples)
    # Warm-up samples produce no feature row and are therefore not scored;
    # align the ground truth to the rows that actually exist.
    y_true = y_all[idx]
    kinds = [kinds_all[i] for i in idx]
    Xs = bundle["scaler"].transform(X)
    scores = bundle["model"].decision_function(Xs)
    forest_pred = (bundle["model"].predict(Xs) == -1).astype(int)

    limits = PlausibilityLimits()
    guard_pred = _guard_flags(test_samples, idx, limits)
    combined = np.maximum(forest_pred, guard_pred)

    out: dict = {
        "note": (
            "Synthetic benchmark only: faults were injected by "
            "homepilot_ai.anomaly.dataset. NOT real-world performance."
        ),
        "train_samples_raw": len(train_samples),
        "test_samples_raw": len(test_samples),
        "test_samples_scored": int(X.shape[0]),
        "warmup_samples_excluded": int(len(test_samples) - X.shape[0]),
        "true_anomaly_rate": float(y_true.mean()),
        "variants": {},
    }
    for name, pred in (("forest_only", forest_pred), ("forest_plus_rule_guard", combined)):
        p, r, f1, _ = precision_recall_fscore_support(
            y_true, pred, average="binary", zero_division=0
        )
        tn, fp, fn, tp = confusion_matrix(y_true, pred, labels=[0, 1]).ravel()
        out["variants"][name] = {
            "precision": round(float(p), 4),
            "recall": round(float(r), 4),
            "f1": round(float(f1), 4),
            "tp": int(tp), "fp": int(fp), "fn": int(fn), "tn": int(tn),
            "predicted_anomaly_rate": round(float(pred.mean()), 4),
        }
    try:
        out["roc_auc_decision_function"] = round(float(roc_auc_score(y_true, -scores)), 4)
    except ValueError:
        out["roc_auc_decision_function"] = None
    out["roc_auc_note"] = (
        "Threshold-free: measures how well the score ranks faults above normal "
        "samples, independent of the contamination operating point."
    )

    # Per-fault-kind recall is the actionable number: it says which physical
    # failure the detector is blind to, which an aggregate recall hides.
    kind_arr = np.asarray(kinds)
    out["recall_by_fault_kind"] = {
        kind: {
            "n_samples": int(mask.sum()),
            "recall_forest_only": round(float(forest_pred[mask].mean()), 4),
            "recall_with_rule_guard": round(float(combined[mask].mean()), 4),
        }
        for kind in ANOMALY_KINDS
        if (mask := (kind_arr == kind)).sum() > 0
    }
    normal = kind_arr == ""
    out["false_alarm_rate_on_normal"] = {
        "forest_only": round(float(forest_pred[normal].mean()), 4),
        "with_rule_guard": round(float(combined[normal].mean()), 4),
        "n_normal_samples": int(normal.sum()),
    }
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Evaluate the HomePilot anomaly detector")
    ap.add_argument("--days", type=float, default=7.0)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--model", type=Path, default=None, help="evaluate an existing model file")
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    report = evaluate(days=args.days, seed=args.seed, model_path=args.model)
    text = json.dumps(report, indent=2)
    print(text)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(text, encoding="utf-8")
        log.info("wrote %s", args.json_out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
