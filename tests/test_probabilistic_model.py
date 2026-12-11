"""Unit tests for Step 2 walk-forward calibrated probabilistic model."""
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from model.decision_engine import NepseDecisionEngine
from model.probabilistic_model import (
    CLASSES,
    CalibratedNepseModel,
    FEATURE_NAMES,
)


def _make_synthetic_dataset(n: int = 400) -> pd.DataFrame:
    rng = np.random.default_rng(42)
    dates = pd.bdate_range(end="2026-12-11", periods=n)
    data = {col: rng.normal(0.0, 1.0, n) for col in FEATURE_NAMES}
    # Create a clear signal so logistic fit beats random baseline
    signal = 1.5 * data["vol_zscore"] + 1.2 * data["ret_1d"] - 0.8 * data["overbought_flag"]
    labels = np.where(signal > 0.7, 0, np.where(signal < -0.7, 2, 1))
    data["symbol"] = ["SHIVM"] * n
    data["date"] = [d.strftime("%Y-%m-%d") for d in dates]
    data["label"] = labels
    data["fwd_ret_pct"] = signal * 2.0
    return pd.DataFrame(data)


class TestCalibratedNepseModel(unittest.TestCase):
    def test_walk_forward_fit_calibration_and_roundtrip(self):
        ds = _make_synthetic_dataset(450)
        model = CalibratedNepseModel()
        metrics = model.fit_walk_forward(ds)

        self.assertLess(metrics["test_brier"], metrics["baseline_brier"])
        self.assertLess(metrics["test_logloss"], metrics["baseline_logloss"])
        self.assertGreater(metrics["test_accuracy"], 0.65)

        sample_feats = {k: 0.5 for k in FEATURE_NAMES}
        probs = model.predict_proba(sample_feats)
        self.assertEqual(set(probs.keys()), set(CLASSES))
        self.assertAlmostEqual(sum(probs.values()), 1.0, places=3)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test_model.json"
            model.save(p)
            loaded = CalibratedNepseModel.load(p)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.predict_proba(sample_feats), probs)

    def test_decision_engine_uses_ml_predictor(self):
        ds = _make_synthetic_dataset(300)
        model = CalibratedNepseModel()
        model.fit_walk_forward(ds)

        engine = NepseDecisionEngine(min_volume=100, ml_predictor=model.predict_proba)
        dates = pd.bdate_range(end="2026-12-11", periods=40)
        df = pd.DataFrame(
            {
                "date": [d.strftime("%Y-%m-%d") for d in dates],
                "open": np.linspace(100, 110, 40),
                "high": np.linspace(101, 112, 40),
                "low": np.linspace(99, 109, 40),
                "close": np.linspace(100.5, 111, 40),
                "volume": np.full(40, 20000.0),
            }
        )
        pkt = engine.evaluate("SHIVM", df)
        self.assertEqual(pkt.backend, "calibrated_ml")
        self.assertAlmostEqual(sum(pkt.action.probabilities.values()), 1.0, places=4)


if __name__ == "__main__":
    unittest.main()
