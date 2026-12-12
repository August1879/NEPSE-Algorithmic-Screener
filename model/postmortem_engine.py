"""
Swing Trade Post-Mortem, Trap Detection & Self-Improvement Engine (Step 5).

Grades past swing predictions against actual NEPSE market moves, inspects failed
calls across charts (bull-trap / pump exhaustion / climax volume), news shocks,
market breadth, fundamentals, and floorsheet broker concentration, and records
structured lessons so the decision engine and local Ollama Qwen 3.5 stop
repeating the same traps.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

import pandas as pd

from .decision_engine import extract_chart_features
from .engine import NepseTechnicalEngine

logger = logging.getLogger(__name__)


def compute_trap_signals(
    features: Dict[str, float],
    floorsheet: Optional[Dict[str, Any]] = None,
    fundamentals: Optional[Dict[str, Any]] = None,
) -> Dict[str, float]:
    """
    Computes quantitative trap, manipulation, and valuation stretch indicators
    (all scaled 0.0 to 1.0) from chart features, floorsheet broker metrics,
    and company fundamentals.
    """
    if not features:
        return {
            "upper_wick_trap": 0.0,
            "pump_exhaustion": 0.0,
            "volume_climax_reversal": 0.0,
            "broker_cornering_risk": 0.0,
            "valuation_stretch_risk": 0.0,
            "trap_risk_score": 0.0,
        }

    upper_wick = float(features.get("upper_wick_ratio", 0.0))
    body_r = float(features.get("body_ratio", 0.0))
    vol_z = float(features.get("vol_zscore", 0.0))
    rsi = float(features.get("rsi_14", 50.0))
    ret_5d = float(features.get("ret_5d", 0.0))
    ret_1d = float(features.get("ret_1d", 0.0))

    # 1. Bull trap / rejection wick at highs with heavy volume
    upper_wick_trap = 0.0
    if upper_wick >= 0.45 and vol_z >= 1.2:
        upper_wick_trap = min(1.0, (upper_wick - 0.35) * 1.4 + max(0.0, vol_z - 1.0) * 0.15)
    elif upper_wick >= 0.55:
        upper_wick_trap = 0.55

    # 2. Parabolic pump exhaustion (chasing after >12% 5-day surge & overbought RSI)
    pump_exhaustion = 0.0
    if ret_5d >= 10.0 and rsi >= 68.0:
        pump_exhaustion = min(1.0, (ret_5d - 8.0) / 15.0 + max(0.0, rsi - 68.0) / 25.0)

    # 3. Volume climax reversal (huge volume spike closing red / weak body)
    volume_climax_reversal = 0.0
    if vol_z >= 2.0 and (ret_1d < -0.5 or body_r < -0.2):
        volume_climax_reversal = min(1.0, 0.45 + (vol_z - 2.0) * 0.2)

    # 4. Floorsheet broker cornering / wash-trade self-matching
    broker_cornering_risk = 0.0
    if floorsheet:
        broker_cornering_risk = float(floorsheet.get("manipulation_risk_score") or 0.0)
        if floorsheet.get("wash_trade_flag"):
            broker_cornering_risk = max(broker_cornering_risk, 0.75)

    # 5. Fundamental valuation stretch (negative EPS or extreme P/E > 60)
    valuation_stretch_risk = 0.0
    if fundamentals:
        eps = fundamentals.get("eps")
        pe = fundamentals.get("pe_ratio")
        if eps is not None and float(eps) < 0:
            valuation_stretch_risk = 0.75
        elif pe is not None and float(pe) > 65.0:
            valuation_stretch_risk = min(1.0, (float(pe) - 50.0) / 60.0)

    # Weighted composite trap risk (capped at 1.0)
    trap_risk_score = min(
        1.0,
        0.30 * upper_wick_trap
        + 0.25 * pump_exhaustion
        + 0.20 * volume_climax_reversal
        + 0.35 * broker_cornering_risk
        + 0.20 * valuation_stretch_risk,
    )

    return {
        "upper_wick_trap": round(upper_wick_trap, 4),
        "pump_exhaustion": round(pump_exhaustion, 4),
        "volume_climax_reversal": round(volume_climax_reversal, 4),
        "broker_cornering_risk": round(broker_cornering_risk, 4),
        "valuation_stretch_risk": round(valuation_stretch_risk, 4),
        "trap_risk_score": round(trap_risk_score, 4),
    }


def classify_failure_root_cause(
    predicted_action: str,
    actual_outcome: str,
    trap_signals: Dict[str, float],
    psychology: Optional[Dict[str, Any]] = None,
    headlines: Optional[List[str]] = None,
) -> str:
    """Deterministically tags the primary reason a swing call failed."""
    if trap_signals.get("broker_cornering_risk", 0.0) >= 0.55:
        return "WASH_TRADE_MANIPULATION"
    if trap_signals.get("upper_wick_trap", 0.0) >= 0.50:
        return "BULL_TRAP" if predicted_action == "BUY" else "BEAR_TRAP"
    if trap_signals.get("pump_exhaustion", 0.0) >= 0.50:
        return "PUMP_EXHAUSTION"
    if trap_signals.get("volume_climax_reversal", 0.0) >= 0.50:
        return "VOLUME_CLIMAX_REVERSAL"
    if trap_signals.get("valuation_stretch_risk", 0.0) >= 0.60 and predicted_action == "BUY":
        return "WEAK_FUNDAMENTALS"
    if psychology:
        fg = psychology.get("fear_greed_score")
        if fg is not None:
            if predicted_action == "BUY" and float(fg) <= 35.0:
                return "MARKET_DOWNTURN"
            if predicted_action == "SELL" and float(fg) >= 68.0:
                return "MARKET_EUPHORIA_SQUEEZE"
    if headlines:
        shock_words = ("nrb", "sebon", "penalty", "loss", "dividend", "bonus", "circuit", "investigation", "rate")
        joined = " ".join(headlines).lower()
        if any(w in joined for w in shock_words):
            return "NEWS_SHOCK"
    return "FALSE_BREAKOUT" if predicted_action == "BUY" else "FAILED_BREAKDOWN"


class SwingPostMortemEngine:
    """
    Grades past swing predictions against actual NEPSE prices and runs
    multi-source failure autopsies (chart traps + news + market breadth +
    fundamentals + floorsheet broker concentration).
    """

    def __init__(self, db_manager, ollama_judge=None):
        self.db = db_manager
        self.ollama_judge = ollama_judge

    def run_autopsy(
        self,
        horizon_days: int = 5,
        up_threshold: float = 0.035,
        down_threshold: float = -0.035,
        use_ollama: bool = False,
    ) -> Dict[str, Any]:
        stats = self.db.resolve_decision_outcomes(
            horizon_days=horizon_days,
            up_threshold=up_threshold,
            down_threshold=down_threshold,
        )
        failed_rows = self.db.get_unautopsied_failed_decisions(limit=30)
        analyzed = 0
        cause_counts: Dict[str, int] = {}

        for row in failed_rows:
            sym = row["symbol"]
            dec_date = row["decision_date"]
            pred_action = row["action"]
            actual_outcome = row["outcome_label"]
            ret_pct = round(float(row["outcome_5d_return"] or 0.0) * 100.0, 2)

            # Reconstruct chart features as of decision_date
            hist = self.db.get_historical_eod(sym, limit=250)
            features: Dict[str, float] = {}
            if hist is not None and not hist.empty:
                hist_upto = hist[hist["date"].astype(str).str[:10] <= dec_date]
                if len(hist_upto) >= 20:
                    enriched = NepseTechnicalEngine.enrich_dataframe(hist_upto)
                    features = extract_chart_features(enriched)

            floorsheet = self.db.get_latest_floorsheet(sym, as_of_date=dec_date)
            fundamentals = self.db.get_latest_fundamentals(sym)
            psychology = self.db.get_psychology_on_date(dec_date)
            headlines = self.db.get_news_around_date(dec_date, window_days=horizon_days, limit=5)

            traps = compute_trap_signals(features, floorsheet=floorsheet, fundamentals=fundamentals)
            cause = classify_failure_root_cause(
                pred_action,
                actual_outcome,
                traps,
                psychology=psychology,
                headlines=headlines,
            )
            cause_counts[cause] = cause_counts.get(cause, 0) + 1

            summary = (
                f"{sym} ({dec_date}): Predicted {pred_action}, actual {actual_outcome} ({ret_pct:+.2f}%). "
                f"Primary cause: {cause} (trap_risk={traps['trap_risk_score']:.2f})."
            )

            self.db.save_failure_lesson(
                ledger_id=int(row["id"]),
                symbol=sym,
                decision_date=dec_date,
                predicted_action=pred_action,
                actual_outcome=actual_outcome,
                return_5d_pct=ret_pct,
                root_cause_tag=cause,
                trap_signals_json=json.dumps(traps),
                news_context="; ".join(headlines[:3]) if headlines else "",
                psych_context=json.dumps(psychology or {}),
                broker_context=json.dumps(floorsheet or {}),
                fundamentals_context=json.dumps(fundamentals or {}),
                lesson_summary=summary,
            )
            analyzed += 1

        return {
            "ledger_stats": stats,
            "newly_autopsied": analyzed,
            "root_causes": cause_counts,
        }
