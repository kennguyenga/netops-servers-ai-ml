"""
Train the window-level anomaly classifier.

Generates a labeled training set using the simulator across multiple seeds,
extracts window-level features, fits a random forest, and pickles it to
`data/classifier.pkl` where MLDetector will find it.

Random forest is the baseline the CIC-DDoS2019 literature consistently
reports as strong on flow-based features. Swap for XGBoost or an LSTM
over raw samples if you want to go further.
"""
from __future__ import annotations

import pickle
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import classification_report
from sklearn.model_selection import train_test_split

from src.simulator import Simulator
from src.features import feature_vector, feature_names, label_for_window


WINDOW_SECONDS = 60
INTERVAL_S = 10


def generate_training_data(n_runs: int = 10, minutes_per_run: int = 120):
    """Produce window-level (X, y) across many simulator seeds for variety."""
    X: list[np.ndarray] = []
    y: list[str] = []

    for seed in range(n_runs):
        sim = Simulator(seed=seed * 7 + 1)
        samples, _ = sim.batch(minutes=minutes_per_run, interval_s=INTERVAL_S)

        # group by link, slide windows of WINDOW_SECONDS
        by_link: dict[str, list[dict]] = defaultdict(list)
        for s in samples:
            by_link[s.link_id].append(s.__dict__)

        for link_id, rows in by_link.items():
            rows.sort(key=lambda r: r["timestamp"])
            step = max(1, WINDOW_SECONDS // INTERVAL_S // 2)  # 50% overlap
            win_size = WINDOW_SECONDS // INTERVAL_S
            for i in range(0, len(rows) - win_size + 1, step):
                window = rows[i: i + win_size]
                X.append(feature_vector(window))
                y.append(label_for_window(window))

    return np.array(X), np.array(y)


def train_and_save(out_path: str = "data/classifier.pkl") -> None:
    print(f"Generating training data... (this takes ~30s)")
    X, y = generate_training_data(n_runs=6, minutes_per_run=90)
    print(f"  {len(X)} windows, {X.shape[1]} features")
    print(f"  Label distribution: {dict(Counter(y))}")

    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.25, stratify=y, random_state=42
    )

    print("Training RandomForestClassifier...")
    clf = RandomForestClassifier(
        n_estimators=120, max_depth=20, min_samples_leaf=2,
        class_weight="balanced", n_jobs=-1, random_state=42,
    )
    clf.fit(X_train, y_train)

    y_pred = clf.predict(X_test)
    print("\nEvaluation:")
    print(classification_report(y_test, y_pred, zero_division=0))

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("wb") as f:
        pickle.dump({
            "model": clf,
            "classes": list(clf.classes_),
            "feature_names": feature_names(),
            "window_seconds": WINDOW_SECONDS,
            "interval_seconds": INTERVAL_S,
        }, f)
    print(f"\nSaved model -> {out}")


if __name__ == "__main__":
    train_and_save()
