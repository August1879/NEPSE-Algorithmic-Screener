"""Unit tests for Jev-style probabilistic decision engine (Step 1)."""
import unittest
import numpy as np
import pandas as pd

from model.decision_engine import (
    ChoiceResult,
    DecisionPacket,
    NepseDecisionEngine,
    NoulResult,
    ScoreResult,
    extract_chart_features,
)


def _make_sample_df(n: int = 60, trend: str = "bullish_breakout") -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-12-11", periods=n)
    if trend == "bullish_breakout":
        # Realistic uptrend + sideways base consolidation (RSI ~55-65), then breakout bar
        base = 100.0 + np.linspace(0.0, 10.0, n) + np.sin(np.arange(n) * 0.9) * 2.5
        base[-6:-1] = [108.0, 107.2, 108.1, 107.6, 108.4]
        base[-1] = 113.5
        closes = base
        vols = np.full(n, 20000.0)
        vols[-1] = 95000.0
    elif trend == "overbought_sell":
        closes = np.linspace(100.0, 185.0, n)
        closes[-1] = 180.0
        vols = np.full(n, 20000.0)
        vols[-1] = 90000.0
    else:
        closes = np.full(n, 100.0)
        vols = np.full(n, 500.0)  # low liquidity

    opens = closes * 0.99
    highs = np.maximum(opens, closes) * 1.01
    lows = np.minimum(opens, closes) * 0.99
    if trend == "overbought_sell":
        opens[-1] = 187.0
        highs[-1] = 188.0
        lows[-1] = 179.0

    return pd.DataFrame(
        {
            "date": [d.strftime("%Y-%m-%d") for d in dates],
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": vols,
        }
    )


class TestDecisionEngine(unittest.TestCase):
    def test_choice_and_score_normalization(self):
        c = ChoiceResult.from_probabilities({"BUY": 3.0, "HOLD": 1.0, "SELL": 1.0})
        self.assertEqual(c.selected, "BUY")
        self.assertAlmostEqual(sum(c.probabilities.values()), 1.0, places=4)
        self.assertAlmostEqual(c.confidence, 0.6, places=4)

        s = ScoreResult.from_level_probs({1: 0.0, 2: 0.1, 3: 0.2, 4: 0.5, 5: 0.2})
        self.assertEqual(s.level, 4)
        self.assertEqual(s.rubric_label, "Strong")
        self.assertAlmostEqual(sum(s.level_probabilities.values()), 1.0, places=4)

        noul = NoulResult.create("Breakout valid?", 0.78, threshold=0.6)
        self.assertTrue(noul.verdict)

    def test_bullish_breakout_returns_buy_packet(self):
        engine = NepseDecisionEngine(min_volume=5000, auto_load_ml=False)
        df = _make_sample_df(60, trend="bullish_breakout")
        pkt = engine.evaluate("SHIVM", df)

        self.assertIsInstance(pkt, DecisionPacket)
        self.assertEqual(pkt.symbol, "SHIVM")
        self.assertTrue(pkt.risk_gate.passed)
        self.assertEqual(pkt.action.selected, "BUY")
        self.assertAlmostEqual(sum(pkt.action.probabilities.values()), 1.0, places=4)
        self.assertGreater(pkt.action.probabilities["BUY"], 0.5)
        self.assertIn("breakout_valid", pkt.nouls)
        self.assertEqual(pkt.to_dict()["symbol"], "SHIVM")

    def test_overbought_climax_returns_sell_packet(self):
        engine = NepseDecisionEngine(min_volume=5000, auto_load_ml=False)
        df = _make_sample_df(60, trend="overbought_sell")
        pkt = engine.evaluate("OVERB", df)
        self.assertEqual(pkt.action.selected, "SELL")

    def test_low_liquidity_blocked_by_risk_gate(self):
        engine = NepseDecisionEngine(min_volume=5000, auto_load_ml=False)
        df = _make_sample_df(60, trend="illiquid")
        pkt = engine.evaluate("ILLIQ", df)

        self.assertFalse(pkt.risk_gate.passed)
        self.assertEqual(pkt.action.selected, "HOLD")
        self.assertGreaterEqual(pkt.action.probabilities["HOLD"], 0.85)

    def test_feature_extractor_has_no_nans(self):
        df = _make_sample_df(60, trend="bullish_breakout")
        feats = extract_chart_features(df, psychology={"fear_greed_index": 62.5})
        self.assertEqual(feats["fear_greed_index"], 62.5)
        for k, v in feats.items():
            self.assertFalse(np.isnan(v), f"Feature {k} is NaN")



    def test_controller_evaluate_decision_and_ollama_fallback(self):
        import tempfile
        from pathlib import Path
        from controller.controller import AppController

        with tempfile.TemporaryDirectory() as tmpdir:
            ctrl = AppController(db_path=Path(tmpdir) / "test_nepse.db")
            watchlist = ctrl.get_watchlist()
            self.assertTrue(len(watchlist) > 0)
            sym = watchlist[0]

            pkt = ctrl.evaluate_decision(sym, use_ollama=False)
            self.assertEqual(pkt.symbol, sym)
            self.assertIn(pkt.action.selected, ("BUY", "HOLD", "SELL"))
            self.assertAlmostEqual(sum(pkt.action.probabilities.values()), 1.0, places=3)

            # Force Ollama endpoint to unreachable port to verify graceful fallback
            ctrl.decision_engine.ollama_judge.base_url = "http://127.0.0.1:1"
            pkt_fallback = ctrl.evaluate_decision(sym, use_ollama=True)
            self.assertEqual(pkt_fallback.symbol, sym)
            self.assertIn(pkt_fallback.action.selected, ("BUY", "HOLD", "SELL"))
            self.assertNotIn("ollama", pkt_fallback.backend)



    def test_ollama_details_tracks_diff_and_error(self):
        from model.decision_engine import OllamaChartJudge

        class MockJudge(OllamaChartJudge):
            def judge(self, symbol, features, **kwargs):
                self.last_model_used = "qwen3.5:8b"
                self.last_latency_sec = 4.2
                return {
                    "p_buy": 0.75,
                    "p_hold": 0.15,
                    "p_sell": 0.10,
                    "setup_score": 4.4,
                    "p_breakout_holds": 0.72,
                    "rationale": "Strong breakout with clean broker flow.",
                }

        dates = pd.bdate_range("2026-01-01", periods=60)
        closes = [100.0 + i * 0.5 for i in range(60)]
        df = pd.DataFrame({
            "date": [d.strftime("%Y-%m-%d") for d in dates],
            "open": closes,
            "high": [c + 1.0 for c in closes],
            "low": [c - 0.5 for c in closes],
            "close": closes,
            "volume": [25000] * 60,
        })
        eng = NepseDecisionEngine(auto_load_ml=False, ollama_judge=MockJudge())
        pkt = eng.evaluate("NABIL", df, use_ollama=True)
        self.assertIsNotNone(pkt.ollama_details)
        self.assertEqual(pkt.ollama_details["status"], "ok")
        self.assertEqual(pkt.ollama_details["latency_sec"], 4.2)
        self.assertIn("delta_probs", pkt.ollama_details)
        self.assertIn("Strong breakout", pkt.ollama_details["rationale"])



    def test_ollama_prefers_fast_qwen3_and_compact_vision_model(self):
        from model.decision_engine import OllamaChartJudge

        installed = [
            "qwen2.5vl:7b",
            "qwen3-vl-16k:latest",
            "qwen3-vl:8b",
            "qwen3-8b-16k:latest",
            "qwen3-8b-24k:latest",
            "qwen3:8b",
        ]
        judge = OllamaChartJudge(model="qwen3.5:8b")
        self.assertEqual(judge.resolve_model(installed, prefer_vision=False), "qwen3:8b")
        self.assertEqual(judge.resolve_model(installed, prefer_vision=True), "qwen2.5vl:7b")



    def test_ollama_extracts_fenced_and_embedded_json(self):
        from model.decision_engine import OllamaChartJudge

        fenced = 'Here is my analysis:\n```json\n{"p_buy": 0.55, "p_hold": 0.30, "p_sell": 0.15, "rationale": "Cup breakout"}\n```'
        parsed = OllamaChartJudge._extract_json_object(fenced)
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed["p_buy"], 0.55, places=2)
        self.assertIsNone(OllamaChartJudge._extract_json_object(""))



    def test_ollama_recovers_truncated_json_output(self):
        from model.decision_engine import OllamaChartJudge

        truncated = '{"p_buy": 0.42, "p_hold": 0.38, "p_sell": 0.20, "setup_score": 3.1, "rationale": "Consolidating near 50 SMA'
        parsed = OllamaChartJudge._extract_json_object(truncated)
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed["p_buy"], 0.42, places=2)
        self.assertAlmostEqual(parsed["p_sell"], 0.20, places=2)
        self.assertIn("Consolidating", parsed["rationale"])


if __name__ == "__main__":
    unittest.main()
