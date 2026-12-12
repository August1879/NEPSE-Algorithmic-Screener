"""
Jev-Style Probabilistic Decision Engine for NEPSE Algorithmic Screener.

Implements typed decision primitives (Choice, Score, Noul) on top of
deterministic technical features and risk gates, with pluggable support for:
  1. Fast local statistical/ML probabilistic scoring (all 467 tickers in <1s)
  2. Optional local Ollama semantic/setup judge (e.g., qwen3.5:8b) via JSON schema
"""
from __future__ import annotations

import json
import math
import re
import time
import urllib.request
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from config import MIN_LIQUIDITY_VOLUME
from .engine import NepseTechnicalEngine


# ---------------------------------------------------------------------------
# Jev-Style Typed Decision Primitives
# ---------------------------------------------------------------------------

def _normalize_probs(raw: Dict[Any, float]) -> Dict[Any, float]:
    clipped = {k: max(0.0, float(v)) for k, v in raw.items()}
    total = sum(clipped.values())
    if total <= 0.0:
        n = len(clipped) or 1
        return {k: round(1.0 / n, 4) for k in clipped}
    probs = {k: v / total for k, v in clipped.items()}
    # Round to 4 decimals while ensuring exact sum == 1.0
    rounded = {k: round(v, 4) for k, v in probs.items()}
    diff = round(1.0 - sum(rounded.values()), 4)
    if rounded and diff != 0.0:
        top_key = max(rounded, key=rounded.get)
        rounded[top_key] = round(rounded[top_key] + diff, 4)
    return rounded


def _softmax(logits: Dict[str, float]) -> Dict[str, float]:
    max_l = max(logits.values())
    exps = {k: math.exp(v - max_l) for k, v in logits.items()}
    return _normalize_probs(exps)


def _sigmoid(x: float) -> float:
    x = max(-20.0, min(20.0, float(x)))
    return 1.0 / (1.0 + math.exp(-x))


@dataclass
class ChoiceResult:
    """Selects one option from a bounded set with a calibrated probability distribution."""
    selected: str
    probabilities: Dict[str, float]
    confidence: float

    @classmethod
    def from_probabilities(cls, probs: Dict[str, float]) -> "ChoiceResult":
        norm = _normalize_probs(probs)
        selected = max(norm, key=norm.get)
        return cls(selected=selected, probabilities=norm, confidence=norm[selected])


@dataclass
class ScoreResult:
    """Evaluates setup quality on an ordered 1..5 rubric with level probabilities."""
    score: float
    level: int
    level_probabilities: Dict[int, float]
    rubric_label: str

    RUBRIC_LABELS = {
        1: "Weak",
        2: "Below Average",
        3: "Neutral",
        4: "Strong",
        5: "High-Conviction",
    }

    @classmethod
    def from_level_probs(cls, level_probs: Dict[int, float]) -> "ScoreResult":
        norm = _normalize_probs(level_probs)
        expected = round(sum(lvl * p for lvl, p in norm.items()), 2)
        level = max(1, min(5, int(round(expected))))
        return cls(
            score=expected,
            level=level,
            level_probabilities=norm,
            rubric_label=cls.RUBRIC_LABELS.get(level, "Neutral"),
        )


@dataclass
class NoulResult:
    """Binary yes/no probabilistic proposition."""
    question: str
    probability: float
    verdict: bool
    threshold: float = 0.5

    @classmethod
    def create(cls, question: str, probability: float, threshold: float = 0.5) -> "NoulResult":
        p = round(max(0.0, min(1.0, float(probability))), 4)
        return cls(question=question, probability=p, verdict=(p >= threshold), threshold=threshold)


@dataclass
class RiskGateResult:
    """Deterministic guardrails that override probabilistic execution."""
    passed: bool
    reasons: List[str] = field(default_factory=list)


@dataclass
class DecisionPacket:
    """Complete structured output for a single symbol at its latest chart bar."""
    symbol: str
    date: Optional[str]
    backend: str
    action: ChoiceResult
    setup_quality: ScoreResult
    nouls: Dict[str, NoulResult]
    risk_gate: RiskGateResult
    features: Dict[str, float]
    ollama_rationale: Optional[str] = None
    ollama_details: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Deterministic Chart Feature Extraction
# ---------------------------------------------------------------------------

def extract_chart_features(
    df: pd.DataFrame,
    psychology: Optional[Dict[str, Any]] = None,
) -> Dict[str, float]:
    """
    Extracts a clean, NaN-free numerical feature vector from OHLCV history.
    Used by both the fast statistical/ML engine and optional Ollama judge.
    """
    if df is None or df.empty:
        return {}

    if "rsi_14" not in df.columns or "vol_zscore" not in df.columns:
        df = NepseTechnicalEngine.enrich_dataframe(df)
    if "sma_20" not in df.columns:
        df = df.copy()
        df["sma_20"] = df["close"].rolling(20, min_periods=5).mean()

    last = df.iloc[-1]
    close = float(last["close"])
    open_p = float(last["open"])
    high_p = float(last["high"])
    low_p = float(last["low"])
    volume = float(last["volume"])

    def _safe_ret(lookback: int) -> float:
        if len(df) > lookback:
            prev_c = float(df.iloc[-(lookback + 1)]["close"])
            if prev_c > 0:
                return round(((close - prev_c) / prev_c) * 100.0, 4)
        return 0.0

    def _safe_dist(col: str) -> float:
        val = last.get(col, np.nan)
        if pd.notna(val) and float(val) > 0:
            return round(((close - float(val)) / float(val)) * 100.0, 4)
        return 0.0

    candle_range = max(high_p - low_p, 1e-9)
    body = close - open_p
    upper_wick = high_p - max(open_p, close)
    lower_wick = min(open_p, close) - low_p

    # 14-bar ATR as % of close
    tail = df.tail(15)
    prev_close_s = tail["close"].shift(1)
    tr = pd.concat(
        [
            (tail["high"] - tail["low"]).abs(),
            (tail["high"] - prev_close_s).abs(),
            (tail["low"] - prev_close_s).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_14 = float(tr.tail(14).mean()) if not tr.empty else 0.0
    atr_pct_14 = round((atr_14 / close) * 100.0, 4) if close > 0 else 0.0

    vol_mean_20 = float(last["vol_mean_20"]) if pd.notna(last.get("vol_mean_20", np.nan)) else 0.0
    vol_ratio_20 = round(volume / vol_mean_20, 4) if vol_mean_20 > 0 else 1.0

    rsi_14 = float(last["rsi_14"]) if pd.notna(last.get("rsi_14", np.nan)) else 50.0
    vol_zscore = float(last["vol_zscore"]) if pd.notna(last.get("vol_zscore", np.nan)) else 0.0

    fear_greed = 50.0
    if psychology and psychology.get("fear_greed_index") is not None:
        try:
            fear_greed = float(psychology["fear_greed_index"])
        except (TypeError, ValueError):
            fear_greed = 50.0

    return {
        "bars": float(len(df)),
        "close": round(close, 2),
        "volume": round(volume, 2),
        "vol_mean_20": round(vol_mean_20, 2),
        "ret_1d": _safe_ret(1),
        "ret_5d": _safe_ret(5),
        "ret_20d": _safe_ret(20),
        "rsi_14": round(rsi_14, 2),
        "vol_zscore": round(vol_zscore, 4),
        "vol_ratio_20": vol_ratio_20,
        "dist_sma20_pct": _safe_dist("sma_20"),
        "dist_sma50_pct": _safe_dist("sma_50"),
        "dist_sma200_pct": _safe_dist("sma_200"),
        "body_ratio": round(body / candle_range, 4),
        "upper_wick_ratio": round(upper_wick / candle_range, 4),
        "lower_wick_ratio": round(lower_wick / candle_range, 4),
        "atr_pct_14": atr_pct_14,
        "fear_greed_index": round(fear_greed, 2),
    }


# ---------------------------------------------------------------------------
# Optional Local Ollama Adapter (e.g., qwen3.5:8b)
# ---------------------------------------------------------------------------

class OllamaChartJudge:
    """
    Optional local LLM decision judge using Ollama's structured JSON output.
    Designed for on-demand evaluation of a selected chart + news headlines
    using models like `qwen3.5:8b` running at http://localhost:11434.
    """

    JSON_SCHEMA = {
        "type": "object",
        "properties": {
            "p_buy": {"type": "number"},
            "p_hold": {"type": "number"},
            "p_sell": {"type": "number"},
            "setup_score": {"type": "number"},
            "p_breakout_holds": {"type": "number"},
            "rationale": {"type": "string"},
        },
        "required": ["p_buy", "p_hold", "p_sell", "setup_score", "p_breakout_holds"],
    }

    def __init__(
        self,
        model: str = "qwen3.5:8b",
        base_url: str = "http://localhost:11434",
        timeout: float = 180.0,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._resolved_model: Optional[str] = None
        self.last_error: Optional[str] = None
        self.last_latency_sec: Optional[float] = None
        self.last_model_used: Optional[str] = None

    def list_installed_models(self) -> List[str]:
        try:
            req = urllib.request.Request(f"{self.base_url}/api/tags", method="GET")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                if resp.status != 200:
                    return []
                payload = json.loads(resp.read().decode("utf-8"))
                return [m.get("name", "") for m in payload.get("models", []) if m.get("name")]
        except Exception:
            return []

    def resolve_model(self, installed: Optional[List[str]] = None, prefer_vision: bool = False) -> str:
        """
        Resolves the best matching local Ollama model tag:
          - Text mode (`prefer_vision=False`): prefers fast standard tags (`qwen3.5:8b`, `qwen3:8b`)
            and avoids heavy `-16k`/`-24k` or `-vl` variants.
          - Vision mode (`prefer_vision=True`): prefers compact vision tags (`qwen3-vl:8b`, `qwen2.5vl:7b`)
            and avoids heavy `-16k`/`-24k` variants.
        """
        models = installed if installed is not None else self.list_installed_models()
        if not models:
            return "qwen3-vl:8b" if prefer_vision else self.model
        lower_map = {m.lower(): m for m in models}

        if prefer_vision:
            for exact in ("qwen2.5vl:7b", "qwen2.5vl:latest", "qwen3-vl:8b", "qwen3-vl:latest"):
                if exact in lower_map:
                    return lower_map[exact]
            # Any compact VL model without 16k/24k suffix
            for m in models:
                ml = m.lower()
                if "vl" in ml and "16k" not in ml and "24k" not in ml:
                    return m
            for m in models:
                if "vl" in m.lower():
                    return m
            return models[0]

        # Fast text mode: exact preferred tags first
        for exact in (self.model.lower(), "qwen3:8b", "qwen3.5:latest", "qwen3:latest", "qwen2.5:7b"):
            if exact in lower_map:
                return lower_map[exact]
        # Any non-VL, non-16k/24k qwen model
        for prefix in ("qwen3.5", "qwen3", "qwen"):
            for m in models:
                ml = m.lower()
                if ml.startswith(prefix) and "vl" not in ml and "16k" not in ml and "24k" not in ml:
                    return m
        # Fallback to any non-VL qwen model, then any qwen model
        for prefix in ("qwen3.5", "qwen3", "qwen"):
            for m in models:
                if m.lower().startswith(prefix) and "vl" not in m.lower():
                    return m
        for prefix in ("qwen3.5", "qwen3", "qwen"):
            for m in models:
                if m.lower().startswith(prefix):
                    return m
        return models[0]

    @staticmethod
    def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
        """Extracts the first valid JSON object from raw or markdown-fenced LLM output."""
        if not text:
            return None
        cleaned = re.sub(r"```(?:json)?", "", text, flags=re.IGNORECASE).replace("```", "").strip()
        try:
            obj = json.loads(cleaned)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        # Fallback 1: locate outermost {...} block
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            try:
                obj = json.loads(cleaned[start : end + 1])
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass

        # Fallback 2: recover core numeric keys if JSON was truncated before closing brace
        pb = re.search(r'"p_buy"\s*:\s*([0-9]*\.?[0-9]+)', cleaned)
        ph = re.search(r'"p_hold"\s*:\s*([0-9]*\.?[0-9]+)', cleaned)
        ps = re.search(r'"p_sell"\s*:\s*([0-9]*\.?[0-9]+)', cleaned)
        if pb and ph and ps:
            recovered: Dict[str, Any] = {
                "p_buy": float(pb.group(1)),
                "p_hold": float(ph.group(1)),
                "p_sell": float(ps.group(1)),
            }
            sc = re.search(r'"setup_score"\s*:\s*([0-9]*\.?[0-9]+)', cleaned)
            bh = re.search(r'"p_breakout_holds"\s*:\s*([0-9]*\.?[0-9]+)', cleaned)
            rat = re.search(r'"rationale"\s*:\s*"([^"]*)', cleaned)
            if sc:
                recovered["setup_score"] = float(sc.group(1))
            if bh:
                recovered["p_breakout_holds"] = float(bh.group(1))
            if rat:
                recovered["rationale"] = rat.group(1).strip()
            return recovered
        return None

    def is_available(self) -> bool:
        try:
            req = urllib.request.Request(f"{self.base_url}/api/tags", method="GET")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                return resp.status == 200
        except Exception:
            return False

    def judge(
        self,
        symbol: str,
        features: Dict[str, float],
        headlines: Optional[List[str]] = None,
        fundamentals: Optional[Dict[str, Any]] = None,
        floorsheet: Optional[Dict[str, Any]] = None,
        recent_lessons: Optional[List[str]] = None,
        chart_image_b64: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        is_vision = bool(chart_image_b64)
        prompt_payload = {
            "symbol": symbol,
            "market": "NEPSE",
            "features": features,
            "fundamentals": fundamentals or {},
            "floorsheet_broker_summary": floorsheet or {},
            "recent_headlines": (headlines or [])[:5],
            "past_failure_lessons": (recent_lessons or [])[:3],
            "task": (
                "Inspect the attached candlestick chart image (support/resistance, trendlines, wicks, "
                "bull/bear traps, volume surges) together with the numerical features and return "
                "calibrated swing probabilities p_buy, p_hold, p_sell (summing to 1.0), setup_score (1-5), "
                "p_breakout_holds (0-1), and concise visual rationale."
                if is_vision
                else (
                    "Return calibrated swing trading probabilities p_buy, p_hold, p_sell "
                    "(non-negative, summing to 1.0), setup_score (1 to 5), and "
                    "p_breakout_holds (0 to 1) for the next 5-10 NEPSE trading sessions. "
                    "Explicitly penalize bull traps, wash-trade broker concentration, "
                    "pump exhaustion, and repeated past failure patterns."
                )
            ),
        }
        self.last_error = None
        self.last_latency_sec = None
        chosen_model = self.resolve_model(prefer_vision=is_vision)
        self.last_model_used = chosen_model

        user_msg: Dict[str, Any] = {"role": "user", "content": json.dumps(prompt_payload)}
        if is_vision and chart_image_b64:
            user_msg["images"] = [chart_image_b64]

        is_qwen3_vl = is_vision and "qwen3" in chosen_model.lower()
        req_obj: Dict[str, Any] = {
            "model": chosen_model,
            "stream": False,
            "keep_alive": "15m",
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a quantitative NEPSE swing chart classifier. "
                        "Respond with ONLY a single raw JSON object (no markdown, no explanation outside JSON) "
                        "containing keys: p_buy, p_hold, p_sell (numbers summing to 1.0), "
                        "setup_score (1-5), p_breakout_holds (0-1), and rationale (max 30 words)."
                    ),
                },
                user_msg,
            ],
            "options": {
                "temperature": 0.1,
                "num_ctx": 4096 if is_vision else 2048,
                "num_predict": 1024 if is_qwen3_vl else 512,
            },
        }
        if not is_vision:
            req_obj["think"] = False
        if not is_qwen3_vl:
            req_obj["format"] = "json"
        body = json.dumps(req_obj).encode("utf-8")

        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(
                f"{self.base_url}/api/chat",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.last_latency_sec = round(time.perf_counter() - t0, 2)
                msg = data.get("message", {}) or {}
                content = (msg.get("content") or "").strip()
                thinking = (msg.get("thinking") or "").strip()
                parsed = self._extract_json_object(content) or self._extract_json_object(thinking)
                if not parsed:
                    raise ValueError(f"Model returned no valid JSON object (content len={len(content)}).")
                self._resolved_model = chosen_model
                return parsed
        except Exception as e:
            self.last_latency_sec = round(time.perf_counter() - t0, 2)
            self.last_error = str(e)
            return None


# ---------------------------------------------------------------------------
# Main Probabilistic Decision Engine
# ---------------------------------------------------------------------------

class NepseDecisionEngine:
    """
    Produces Jev-style typed decisions (Choice, Score, Noul) with deterministic
    risk gates. Supports plugging in a trained ML predictor (Step 2) and/or an
    optional local Ollama judge (`qwen3.5:8b`).
    """

    def __init__(
        self,
        min_volume: int = MIN_LIQUIDITY_VOLUME,
        min_bars: int = 20,
        ml_predictor: Optional[Callable[[Dict[str, float]], Dict[str, float]]] = None,
        auto_load_ml: bool = True,
        ollama_judge: Optional[OllamaChartJudge] = None,
        ollama_weight: float = 0.25,
    ):
        self.min_volume = min_volume
        self.min_bars = min_bars
        self.ml_predictor = ml_predictor
        if self.ml_predictor is None and auto_load_ml:
            try:
                from .probabilistic_model import CalibratedNepseModel
                loaded = CalibratedNepseModel.load()
                if loaded is not None:
                    self.ml_predictor = loaded.predict_proba
            except Exception:
                pass
        self.ollama_judge = ollama_judge
        self.ollama_weight = max(0.0, min(0.5, float(ollama_weight)))

    def _evaluate_risk_gate(self, features: Dict[str, float]) -> RiskGateResult:
        reasons: List[str] = []
        if not features or features.get("bars", 0) < self.min_bars:
            reasons.append(f"Insufficient history (< {self.min_bars} bars)")
        eff_vol = max(features.get("volume", 0), features.get("vol_mean_20", 0))
        if eff_vol < self.min_volume:
            reasons.append(f"Low liquidity (20d avg volume < {self.min_volume:,})")
        ret_1d = features.get("ret_1d", 0.0)
        if abs(ret_1d) >= 9.9:
            reasons.append(f"NEPSE circuit limit hit ({ret_1d:+.2f}%)")
        return RiskGateResult(passed=(len(reasons) == 0), reasons=reasons)

    def _statistical_action_probs(self, f: Dict[str, float]) -> Dict[str, float]:
        """
        Fast deterministic-feature softmax baseline (Step 1).
        Replaced/augmented by the walk-forward calibrated ML classifier in Step 2.
        """
        rsi = f["rsi_14"]
        vol_z = f["vol_zscore"]
        d20 = f["dist_sma20_pct"]
        d50 = f["dist_sma50_pct"]
        d200 = f["dist_sma200_pct"]
        ret_1d = f["ret_1d"]
        body_r = f["body_ratio"]
        lower_wick = f["lower_wick_ratio"]

        buy_logit = 0.0
        sell_logit = 0.0
        hold_logit = 0.35

        # Trend alignment
        if d200 > 0:
            buy_logit += 0.45
        elif d200 < -3.0:
            sell_logit += 0.45

        if d50 > 0 and d20 > 0:
            buy_logit += 0.35
        elif d50 < -2.0 and d20 < -2.0:
            sell_logit += 0.40

        # RSI regimes (oversold bounce vs momentum vs overbought)
        if rsi < 32.0:
            buy_logit += 0.75 + (0.45 if vol_z > 1.5 else 0.0)
        elif 50.0 <= rsi <= 68.0 and ret_1d > 0:
            buy_logit += 0.40
        elif rsi > 74.0:
            sell_logit += 0.85 + (0.35 if vol_z > 1.5 else 0.0)
        elif rsi < 42.0 and ret_1d < -1.5:
            sell_logit += 0.45

        # Volume confirmation
        if vol_z >= 1.8:
            if ret_1d > 0 or lower_wick >= 0.45:
                buy_logit += 0.65
            elif ret_1d < -1.0:
                sell_logit += 0.70

        # Pullback near 50 SMA in uptrend
        if d200 > 0 and -2.5 <= d50 <= 3.5 and ret_1d >= 0:
            buy_logit += 0.40

        # Candle conviction
        buy_logit += 0.25 * max(0.0, body_r)
        sell_logit += 0.25 * max(0.0, -body_r)

        return _softmax({"BUY": buy_logit, "HOLD": hold_logit, "SELL": sell_logit})

    def _compute_setup_score(
        self, action: ChoiceResult, risk_gate: RiskGateResult, f: Dict[str, float]
    ) -> ScoreResult:
        if not risk_gate.passed:
            return ScoreResult.from_level_probs({1: 0.65, 2: 0.25, 3: 0.10, 4: 0.0, 5: 0.0})

        directional_edge = max(action.probabilities["BUY"], action.probabilities["SELL"])
        vol_bonus = min(0.5, max(0.0, f.get("vol_zscore", 0.0) * 0.2))
        raw_center = 1.0 + 4.0 * min(1.0, max(0.0, (directional_edge - 0.33) / 0.55)) + vol_bonus
        raw_center = max(1.0, min(5.0, raw_center))

        level_weights = {lvl: math.exp(-((lvl - raw_center) ** 2) / 0.9) for lvl in range(1, 6)}
        return ScoreResult.from_level_probs(level_weights)

    def _compute_nouls(self, f: Dict[str, float], action: ChoiceResult) -> Dict[str, NoulResult]:
        trend_score = 0.15 * f["dist_sma200_pct"] + 0.20 * f["dist_sma50_pct"]
        breakout_score = 0.8 * (f["vol_zscore"] - 1.2) + 0.35 * f["ret_1d"] + 0.15 * f["dist_sma20_pct"]
        bounce_score = 0.12 * (35.0 - f["rsi_14"]) + 0.5 * f["lower_wick_ratio"] + 0.3 * f["vol_zscore"]

        return {
            "trend_aligned": NoulResult.create(
                "Is the stock in a confirmed uptrend above major SMAs?",
                _sigmoid(trend_score),
            ),
            "breakout_valid": NoulResult.create(
                "Is current price/volume action a valid breakout setup?",
                _sigmoid(breakout_score),
            ),
            "mean_reversion_bounce": NoulResult.create(
                "Is an oversold mean-reversion bounce likely?",
                _sigmoid(bounce_score),
            ),
            "actionable_edge": NoulResult.create(
                "Does this setup exceed the 60% directional confidence threshold?",
                max(action.probabilities["BUY"], action.probabilities["SELL"]),
                threshold=0.60,
            ),
        }

    def evaluate(
        self,
        symbol: str,
        df: pd.DataFrame,
        psychology: Optional[Dict[str, Any]] = None,
        headlines: Optional[List[str]] = None,
        use_ollama: bool = False,
        fundamentals: Optional[Dict[str, Any]] = None,
        floorsheet: Optional[Dict[str, Any]] = None,
        recent_lessons: Optional[List[str]] = None,
        chart_image_b64: Optional[str] = None,
    ) -> DecisionPacket:
        if df is None or df.empty:
            empty_action = ChoiceResult.from_probabilities({"BUY": 0.0, "HOLD": 1.0, "SELL": 0.0})
            empty_score = ScoreResult.from_level_probs({1: 1.0, 2: 0.0, 3: 0.0, 4: 0.0, 5: 0.0})
            return DecisionPacket(
                symbol=symbol,
                date=None,
                backend="statistical_v1",
                action=empty_action,
                setup_quality=empty_score,
                nouls={},
                risk_gate=RiskGateResult(passed=False, reasons=["No OHLCV data available"]),
                features={},
            )

        features = extract_chart_features(df, psychology=psychology)
        date_str = str(df.iloc[-1]["date"])[:10] if "date" in df.columns else None
        risk_gate = self._evaluate_risk_gate(features)

        stat_probs = self._statistical_action_probs(features)
        backend = "statistical_v1"
        if self.ml_predictor is not None and risk_gate.passed:
            ml_probs = _normalize_probs(self.ml_predictor(features))
            # Hybrid blend: anchors technical regime structure to calibrated NEPSE base rates
            probs = _normalize_probs(
                {k: 0.50 * ml_probs[k] + 0.50 * stat_probs[k] for k in ("BUY", "HOLD", "SELL")}
            )
            backend = "calibrated_ml"
        else:
            probs = stat_probs

        # Step 5: Trap, wash-trade manipulation & valuation-stretch penalty
        from .postmortem_engine import compute_trap_signals
        traps = compute_trap_signals(features, floorsheet=floorsheet, fundamentals=fundamentals)
        trap_risk = traps["trap_risk_score"]
        if risk_gate.passed and trap_risk >= 0.40:
            penalty = min(0.22, (trap_risk - 0.30) * 0.35)
            cut = min(probs["BUY"], penalty)
            probs = _normalize_probs(
                {
                    "BUY": max(0.0, probs["BUY"] - cut),
                    "HOLD": probs["HOLD"] + cut * 0.65,
                    "SELL": probs["SELL"] + cut * 0.35,
                }
            )

        ollama_rationale: Optional[str] = None
        ollama_details: Optional[Dict[str, Any]] = None
        # Optional local Ollama blend (e.g., qwen3.5:8b) on selected ticker
        if use_ollama and self.ollama_judge is not None:
            if not risk_gate.passed:
                ollama_details = {
                    "status": "skipped",
                    "model": self.ollama_judge.model,
                    "error": "Skipped because Risk Gate blocked this ticker (" + "; ".join(risk_gate.reasons) + ").",
                }
            else:
                base_probs = dict(probs)
                llm_out = self.ollama_judge.judge(
                    symbol,
                    features,
                    headlines=headlines,
                    fundamentals=fundamentals,
                    floorsheet=floorsheet,
                    recent_lessons=recent_lessons,
                    chart_image_b64=chart_image_b64,
                )
                model_used = self.ollama_judge.last_model_used or self.ollama_judge.model
                latency = self.ollama_judge.last_latency_sec
                if llm_out:
                    llm_probs = _normalize_probs(
                        {
                            "BUY": llm_out.get("p_buy", 0.0),
                            "HOLD": llm_out.get("p_hold", 1.0),
                            "SELL": llm_out.get("p_sell", 0.0),
                        }
                    )
                    w = self.ollama_weight
                    probs = _normalize_probs(
                        {k: (1.0 - w) * base_probs[k] + w * llm_probs[k] for k in ("BUY", "HOLD", "SELL")}
                    )
                    ollama_rationale = str(llm_out.get("rationale", "")).strip() or None
                    backend = f"{backend}+ollama({model_used})"
                    ollama_details = {
                        "status": "ok",
                        "mode": "vision" if chart_image_b64 else "text",
                        "model": model_used,
                        "latency_sec": latency,
                        "weight": w,
                        "base_probs": base_probs,
                        "ollama_raw_probs": llm_probs,
                        "final_probs": dict(probs),
                        "delta_probs": {k: round(probs[k] - base_probs[k], 4) for k in ("BUY", "HOLD", "SELL")},
                        "setup_score": llm_out.get("setup_score"),
                        "p_breakout_holds": llm_out.get("p_breakout_holds"),
                        "rationale": ollama_rationale or "No written rationale returned by model.",
                    }
                else:
                    ollama_details = {
                        "status": "error",
                        "model": model_used,
                        "latency_sec": latency,
                        "base_probs": base_probs,
                        "error": self.ollama_judge.last_error or "Ollama did not return a valid JSON verdict.",
                    }

        # Hard deterministic risk gate: block directional execution if gate fails
        if not risk_gate.passed:
            probs = _normalize_probs({"BUY": 0.05, "HOLD": 0.90, "SELL": 0.05})

        # Conviction / Abstain rule: require clear directional edge (>= 8% spread & >= HOLD)
        p_buy = probs["BUY"]
        p_hold = probs["HOLD"]
        p_sell = probs["SELL"]
        if not risk_gate.passed:
            selected = "HOLD"
        elif p_buy >= p_hold and (p_buy - p_sell) >= 0.08:
            selected = "BUY"
        elif p_sell >= p_hold and (p_sell - p_buy) >= 0.08:
            selected = "SELL"
        else:
            selected = "HOLD"

        action = ChoiceResult(
            selected=selected,
            probabilities=probs,
            confidence=probs[selected],
        )
        setup_quality = self._compute_setup_score(action, risk_gate, features)
        nouls = self._compute_nouls(features, action)
        nouls["trap_or_manipulation_risk"] = NoulResult.create(
            "Are chart traps, wash-trade broker cornering, or valuation stretch present?",
            trap_risk,
            threshold=0.45,
        )

        return DecisionPacket(
            symbol=symbol,
            date=date_str,
            backend=backend,
            action=action,
            setup_quality=setup_quality,
            nouls=nouls,
            risk_gate=risk_gate,
            features=features,
            ollama_rationale=ollama_rationale,
            ollama_details=ollama_details,
        )
