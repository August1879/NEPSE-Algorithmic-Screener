import tempfile
import unittest
from pathlib import Path

import pandas as pd

from model.database import DatabaseManager
from model.decision_engine import NepseDecisionEngine
from model.fundamentals_floorsheet_scraper import (
    aggregate_floorsheet_df,
    parse_floorsheet_html,
    parse_merolagani_fundamentals_html,
)
from model.postmortem_engine import SwingPostMortemEngine, compute_trap_signals
from model.probabilistic_model import CalibratedNepseModel, train_and_save_from_db


SAMPLE_FUNDAMENTALS_HTML = """
<html><body>
<table>
  <tr><th>Sector</th><td>Commercial Banks</td></tr>
  <tr><th>EPS</th><td>28.45 (FY 81/82 Q3)</td></tr>
  <tr><th>P/E Ratio</th><td>19.20</td></tr>
  <tr><th>PBV</th><td>2.15</td></tr>
  <tr><th>Book Value</th><td>245.50</td></tr>
  <tr><th>Cash Dividend</th><td>12.5%</td></tr>
  <tr><th>Bonus</th><td>10%</td></tr>
</table>
</body></html>
"""

SAMPLE_FLOORSHEET_HTML = """
<html><body>
<table>
  <thead>
    <tr><th>S.N.</th><th>Contract No</th><th>Symbol</th><th>Buyer</th><th>Seller</th><th>Quantity</th><th>Rate</th><th>Amount</th></tr>
  </thead>
  <tbody>
    <tr><td>1</td><td>101</td><td>NABIL</td><td>58</td><td>58</td><td>4000</td><td>540</td><td>2160000</td></tr>
    <tr><td>2</td><td>102</td><td>NABIL</td><td>58</td><td>12</td><td>3000</td><td>542</td><td>1626000</td></tr>
    <tr><td>3</td><td>103</td><td>NABIL</td><td>19</td><td>58</td><td>3000</td><td>541</td><td>1623000</td></tr>
  </tbody>
</table>
</body></html>
"""


class TestStep5PostMortemAndFundamentals(unittest.TestCase):
    def test_fundamentals_html_parse_and_db_roundtrip(self):
        rec = parse_merolagani_fundamentals_html("nabil", SAMPLE_FUNDAMENTALS_HTML, updated_date="2026-12-12")
        self.assertEqual(rec["symbol"], "NABIL")
        self.assertAlmostEqual(rec["eps"], 28.45, places=2)
        self.assertAlmostEqual(rec["pe_ratio"], 19.20, places=2)
        self.assertAlmostEqual(rec["pb_ratio"], 2.15, places=2)
        self.assertEqual(rec["sector"], "Commercial Banks")

        with tempfile.TemporaryDirectory() as tmpdir:
            db = DatabaseManager(Path(tmpdir) / "step5.db")
            db.upsert_fundamentals([rec])
            loaded = db.get_latest_fundamentals("NABIL")
            self.assertIsNotNone(loaded)
            self.assertAlmostEqual(loaded["eps"], 28.45, places=2)

    def test_floorsheet_wash_trade_and_manipulation_detection(self):
        raw_df = parse_floorsheet_html(SAMPLE_FLOORSHEET_HTML)
        self.assertEqual(len(raw_df), 3)
        summaries = aggregate_floorsheet_df(raw_df, trade_date="2026-12-12")
        self.assertEqual(len(summaries), 1)
        s = summaries[0]
        self.assertEqual(s["symbol"], "NABIL")
        self.assertEqual(s["top_buyer_broker"], "58")
        self.assertEqual(s["top_seller_broker"], "58")
        self.assertEqual(s["wash_trade_flag"], 1)
        self.assertGreaterEqual(s["manipulation_risk_score"], 0.70)

    def test_swing_postmortem_autopsy_logs_wash_trade_failure_lesson(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = DatabaseManager(Path(tmpdir) / "autopsy.db")
            dates = pd.bdate_range("2026-01-01", periods=35)
            # Flat base then sharp -8% drop after entry day (index 26)
            closes = [100.0] * 27 + [97.0, 95.0, 93.0, 91.0, 90.0, 89.0, 88.0, 87.0]
            df = pd.DataFrame({
                "date": [d.strftime("%Y-%m-%d") for d in dates],
                "open": closes,
                "high": [c + 1.5 for c in closes],
                "low": [c - 0.5 for c in closes],
                "close": closes,
                "volume": [20000] * len(closes),
                "turnover": [c * 20000 for c in closes],
            })
            db.register_tickers(["TRAPX"])
            db.upsert_eod_data("TRAPX", df)

            entry_date = df["date"].iloc[26]
            db.upsert_floorsheet_summary([{
                "symbol": "TRAPX",
                "date": entry_date,
                "total_trades": 50,
                "total_qty": 20000,
                "total_amount": 2000000,
                "top_buyer_broker": "58",
                "top_buyer_qty": 12000,
                "top_buyer_share_pct": 60.0,
                "top_seller_broker": "58",
                "top_seller_qty": 11000,
                "top_seller_share_pct": 55.0,
                "top3_buyer_concentration_pct": 85.0,
                "top3_seller_concentration_pct": 80.0,
                "net_smart_money_ratio": 0.05,
                "wash_trade_flag": 1,
                "manipulation_risk_score": 0.90,
            }])

            # Log a failed BUY prediction on entry_date
            db.log_decision(
                symbol="TRAPX",
                decision_date=entry_date,
                action="BUY",
                prob_buy=0.62,
                prob_hold=0.22,
                prob_sell=0.16,
                setup_score=3.8,
                backend="calibrated_ml",
                entry_close=100.0,
                risk_gate_passed=True,
            )

            pm = SwingPostMortemEngine(db)
            res = pm.run_autopsy(horizon_days=5, up_threshold=0.035, down_threshold=-0.035)
            self.assertEqual(res["newly_autopsied"], 1)
            self.assertEqual(res["root_causes"].get("WASH_TRADE_MANIPULATION"), 1)

            lessons = db.get_recent_failure_lessons(symbol="TRAPX")
            self.assertEqual(len(lessons), 1)
            self.assertEqual(lessons[0]["root_cause_tag"], "WASH_TRADE_MANIPULATION")

    def test_trap_penalty_reduces_buy_probability_and_adds_noul(self):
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
        eng = NepseDecisionEngine(auto_load_ml=False)
        clean_pkt = eng.evaluate("CLEAN", df)
        trap_pkt = eng.evaluate(
            "CLEAN",
            df,
            floorsheet={"wash_trade_flag": 1, "manipulation_risk_score": 0.95},
            fundamentals={"eps": -5.0, "pe_ratio": 90.0},
        )
        self.assertIn("trap_or_manipulation_risk", trap_pkt.nouls)
        self.assertGreater(trap_pkt.nouls["trap_or_manipulation_risk"].probability, 0.45)
        self.assertLess(trap_pkt.action.probabilities["BUY"], clean_pkt.action.probabilities["BUY"])


if __name__ == "__main__":
    unittest.main()
