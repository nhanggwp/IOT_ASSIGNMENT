"""Train and serialise the Isolation Forest.

Run::

    python -m homepilot_ai.anomaly.train                 # synthetic data
    python -m homepilot_ai.anomaly.train --from-db data/homepilot.db

Training is seeded end to end, so the same command produces a byte-identical
model -- a requirement for being able to say later which model produced which
alert.

**Contamination** is an operating point, not a measurement. The forest is
fitted on a mixture that already contains faults, so it cannot discover its
own anomaly rate. :data:`DEFAULT_CONTAMINATION` chooses where to sit on the
precision/recall curve; ``evaluate.py`` reports the threshold-free ROC-AUC
alongside it so the model's ranking quality can be judged separately from this
choice.
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import StandardScaler

from .dataset import GeneratorConfig, generate
from .detector import MODEL_FORMAT_VERSION
from .features import FEATURE_NAMES, build_matrix

log = logging.getLogger("homepilot.anomaly.train")

DEFAULT_MODEL_PATH = Path(__file__).resolve().parents[3] / "ai" / "models" / "anomaly_iforest.joblib"
DEFAULT_SEED = 42

#: Fraction of samples the forest is allowed to flag. This is an *operating
#: point*, not a property of the data: the model's ranking quality (ROC-AUC
#: ~0.95 on the synthetic benchmark) is independent of it. 0.03 trades a ~1 %
#: false-alarm rate on normal samples for roughly half of all injected faults,
#: which suits a home dashboard -- raise it if missed faults cost more than
#: nuisance alerts.
DEFAULT_CONTAMINATION = 0.03


def load_samples_from_db(db_path: Path, limit: int = 20000) -> list[dict[str, float]]:
    """Pull complete telemetry rows from the gateway's SQLite file."""
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            """SELECT temperature_c, humidity_pct, light_raw, motion, ts
               FROM telemetry
               WHERE temperature_c IS NOT NULL AND humidity_pct IS NOT NULL
               ORDER BY ts ASC LIMIT ?""",
            (limit,),
        ).fetchall()
    finally:
        con.close()
    return [
        {
            "temperature_c": float(r["temperature_c"]),
            "humidity_pct": float(r["humidity_pct"]),
            "light_raw": float(r["light_raw"] or 0),
            "motion": bool(r["motion"] or 0),
            "ts": int(r["ts"]),
        }
        for r in rows
    ]


def train(
    samples: list[dict[str, float]],
    *,
    contamination: float = DEFAULT_CONTAMINATION,
    n_estimators: int = 200,
    seed: int = DEFAULT_SEED,
    source: str = "synthetic",
) -> dict[str, Any]:
    """Fit scaler + forest and return the serialisable bundle."""
    X, _idx = build_matrix(samples)
    if X.shape[0] < 50:
        raise ValueError(
            f"need at least 50 usable samples to train, got {X.shape[0]} "
            f"(from {len(samples)} raw samples after the rolling-window warm-up)"
        )

    scaler = StandardScaler().fit(X)
    model = IsolationForest(
        n_estimators=n_estimators,
        contamination=contamination,
        max_samples="auto",
        random_state=seed,
        n_jobs=1,  # deterministic ordering
    ).fit(scaler.transform(X))

    scores = model.decision_function(scaler.transform(X))
    return {
        "format": MODEL_FORMAT_VERSION,
        "model": model,
        "scaler": scaler,
        "feature_names": FEATURE_NAMES,
        "meta": {
            "n_samples": int(X.shape[0]),
            "n_features": int(X.shape[1]),
            "contamination": contamination,
            "n_estimators": n_estimators,
            "seed": seed,
            "source": source,
            "score_mean": float(np.mean(scores)),
            "score_p01": float(np.percentile(scores, 1)),
            "score_min": float(np.min(scores)),
        },
    }


def train_synthetic_to(out: Path, *, days: float = 7.0, seed: int = DEFAULT_SEED) -> dict[str, Any]:
    """Train on synthetic data and write the artefact to ``out``; returns its meta.

    What the gateway calls on first boot when no model file exists, so a fresh
    clone has a working detector instead of one that is silently switched off.
    Retrain on the gateway's own history with ``--from-db`` once there is some.
    """
    samples, _ = generate(GeneratorConfig(days=days, seed=seed))
    bundle = train(samples, seed=seed, source=f"synthetic:{days}d (auto, first boot)")
    out.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, out)
    return dict(bundle["meta"])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Train the HomePilot anomaly detector")
    ap.add_argument("--from-db", type=Path, help="train on telemetry in a gateway SQLite file")
    ap.add_argument("--days", type=float, default=7.0, help="days of synthetic data (default 7)")
    ap.add_argument("--contamination", type=float, default=DEFAULT_CONTAMINATION)
    ap.add_argument("--n-estimators", type=int, default=200)
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--out", type=Path, default=DEFAULT_MODEL_PATH)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if args.from_db:
        if not args.from_db.exists():
            log.error("no such database: %s", args.from_db)
            return 2
        samples = load_samples_from_db(args.from_db)
        source = f"sqlite:{args.from_db.name}"
        log.info("loaded %d real telemetry rows from %s", len(samples), args.from_db)
        if len(samples) < 50:
            log.error(
                "only %d usable rows -- run the simulator or real devices for longer, "
                "or omit --from-db to train on synthetic data",
                len(samples),
            )
            return 3
    else:
        samples, _ = generate(GeneratorConfig(days=args.days, seed=args.seed))
        source = f"synthetic:{args.days}d"
        log.info("generated %d synthetic samples (%.1f days)", len(samples), args.days)

    bundle = train(
        samples,
        contamination=args.contamination,
        n_estimators=args.n_estimators,
        seed=args.seed,
        source=source,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, args.out)
    log.info("saved model -> %s", args.out)
    print(json.dumps(bundle["meta"], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
