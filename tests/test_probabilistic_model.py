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



    def test_decision_ledger_logging_and_outcome_resolution(self):
        from model.database import DatabaseManager

        with tempfile.TemporaryDirectory() as tmpdir:
            db = DatabaseManager(Path(tmpdir) / "ledger_test.db")
            dates = pd.bdate_range("2026-01-01", periods=10)
            # Rally > +4% within 5 bars -> BUY outcome
            closes = [100.0, 101.0, 103.0, 106.0, 107.0, 108.0, 109.0, 110.0, 111.0, 112.0]
            df = pd.DataFrame({
                "date": [d.strftime("%Y-%m-%d") for d in dates],
                "open": closes,
                "high": [c + 1.0 for c in closes],
                "low": [c - 0.5 for c in closes],
                "close": closes,
                "volume": [15000] * len(closes),
                "turnover": [c * 15000 for c in closes],
            })
            db.register_tickers(["NABIL"])
            db.upsert_eod_data("NABIL", df)

            db.log_decision(
                symbol="NABIL",
                decision_date=df["date"].iloc[0],
                action="BUY",
                prob_buy=0.70,
                prob_hold=0.20,
                prob_sell=0.10,
                setup_score=4.2,
                backend="ml_calibrated+ollama(qwen3.5:8b)",
                entry_close=100.0,
                risk_gate_passed=True,
                ollama_rationale="Strong breakout volume",
            )

            stats = db.resolve_decision_outcomes(horizon_days=5, up_threshold=0.04, down_threshold=-0.04)
            self.assertEqual(stats["total_logged"], 1)
            self.assertEqual(stats["resolved_count"], 1)
            self.assertEqual(stats["newly_resolved"], 1)
            self.assertEqual(stats["hit_rate"], 1.0)
            self.assertLess(stats["brier_score"], 0.20)

    def test_ollama_model_tag_auto_resolution(self):
        from model.decision_engine import OllamaChartJudge

        judge = OllamaChartJudge(model="qwen3.5:8b")
        self.assertEqual(judge.resolve_model(["llama3.2:latest", "qwen3.5:8b"]), "qwen3.5:8b")
        self.assertEqual(judge.resolve_model(["llama3.2:latest", "qwen3.5:latest"]), "qwen3.5:latest")
        self.assertEqual(judge.resolve_model(["qwen3:8b", "mistral:latest"]), "qwen3:8b")



    def test_daily_auto_retrain_workflow_and_cloud_model_url(self):
        import config
        wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "nepse_auto_scraper.yml"
        wf_text = wf_path.read_text(encoding="utf-8")
        self.assertIn("train_probability_model.py", wf_text)
        self.assertTrue(config.GITHUB_RAW_MODEL_URL.endswith("data/nepse_prob_model.json"))


if __name__ == "__main__":
    unittest.main()
