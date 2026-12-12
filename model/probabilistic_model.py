"""
Walk-Forward Calibrated Probabilistic Model for NEPSE (Step 2).

Uses pure NumPy + SciPy (zero extra PyInstaller dependencies) to train an
L2-regularized multinomial logistic classifier with temperature scaling on
triple-barrier labels built directly from `data/nepse_cache.db`.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from scipy.optimize import minimize

from config import BASE_DIR, DB_PATH, MIN_LIQUIDITY_VOLUME
from .engine import NepseTechnicalEngine

DEFAULT_MODEL_PATH = BASE_DIR / "data" / "nepse_prob_model.json"
CLASSES = ["BUY", "HOLD", "SELL"]
CLASS_TO_IDX = {c: i for i, c in enumerate(CLASSES)}

FEATURE_NAMES = [
    "ret_1d",
    "ret_5d",
    "ret_20d",
    "rsi_14",
    "vol_zscore",
    "vol_ratio_20",
    "dist_sma20_pct",
    "dist_sma50_pct",
    "dist_sma200_pct",
    "body_ratio",
    "upper_wick_ratio",
    "lower_wick_ratio",
    "atr_pct_14",
    "fear_greed_index",
    # Nonlinear interaction features
    "oversold_vol_x",
    "breakout_vol_x",
    "overbought_flag",
]


def features_dict_to_vector(f: Dict[str, float]) -> np.ndarray:
    """Converts an `extract_chart_features` dict into a fixed-order float vector."""
    rsi = float(f.get("rsi_14", 50.0))
    vol_z = float(f.get("vol_zscore", 0.0))
    ret_1d = float(f.get("ret_1d", 0.0))
    d20 = float(f.get("dist_sma20_pct", 0.0))

    oversold_vol_x = max(0.0, (35.0 - rsi) / 15.0) * max(0.0, vol_z)
    breakout_vol_x = max(0.0, ret_1d / 5.0) * max(0.0, vol_z) * (1.0 if d20 > 0 else 0.0)
    overbought_flag = max(0.0, (rsi - 70.0) / 15.0)

    vals = [
        float(f.get("ret_1d", 0.0)),
        float(f.get("ret_5d", 0.0)),
        float(f.get("ret_20d", 0.0)),
        rsi,
        vol_z,
        min(10.0, float(f.get("vol_ratio_20", 1.0))),
        max(-40.0, min(40.0, d20)),
        max(-50.0, min(50.0, float(f.get("dist_sma50_pct", 0.0)))),
        max(-60.0, min(60.0, float(f.get("dist_sma200_pct", 0.0)))),
        float(f.get("body_ratio", 0.0)),
        float(f.get("upper_wick_ratio", 0.0)),
        float(f.get("lower_wick_ratio", 0.0)),
        min(20.0, float(f.get("atr_pct_14", 0.0))),
        float(f.get("fear_greed_index", 50.0)),
        oversold_vol_x,
        breakout_vol_x,
        overbought_flag,
    ]
    arr = np.asarray(vals, dtype=np.float64)
    return np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)


def _softmax_matrix(logits: np.ndarray) -> np.ndarray:
    shifted = logits - np.max(logits, axis=1, keepdims=True)
    exps = np.exp(shifted)
    return exps / np.sum(exps, axis=1, keepdims=True)


def _multiclass_brier(probs: np.ndarray, y: np.ndarray) -> float:
    n, k = probs.shape
    onehot = np.zeros((n, k), dtype=np.float64)
    onehot[np.arange(n), y] = 1.0
    return float(np.mean(np.sum((probs - onehot) ** 2, axis=1)))


def _multiclass_logloss(probs: np.ndarray, y: np.ndarray) -> float:
    eps = 1e-12
    p_true = np.clip(probs[np.arange(len(y)), y], eps, 1.0)
    return float(-np.mean(np.log(p_true)))


def build_triple_barrier_dataset(
    db_path: Path = DB_PATH,
    horizon: int = 5,
    up_pct: float = 3.5,
    down_pct: float = 3.5,
    min_volume: int = MIN_LIQUIDITY_VOLUME,
) -> pd.DataFrame:
    """
    Vectorized feature + triple-barrier label builder across all NEPSE tickers
    in SQLite. Each bar at time t is labeled strictly from future bars [t+1..t+horizon]:
      - BUY  (0): high reaches +up_pct% before low reaches -down_pct%
      - SELL (2): low reaches -down_pct% before high reaches +up_pct%
      - HOLD (1): neither barrier hit within `horizon` sessions
    """
    conn = sqlite3.connect(str(db_path))
    try:
        prices_df = pd.read_sql_query(
            "SELECT symbol, date, open, high, low, close, volume FROM eod_prices ORDER BY symbol, date ASC",
            conn,
        )
        try:
            psych_df = pd.read_sql_query(
                "SELECT date, fear_greed_score FROM market_psychology", conn
            )
            psych_map = dict(zip(psych_df["date"].astype(str).str[:10], psych_df["fear_greed_score"]))
        except Exception:
            psych_map = {}
    finally:
        conn.close()

    if prices_df.empty:
        return pd.DataFrame()

    rows_out: List[pd.DataFrame] = []
    up_mult = 1.0 + (up_pct / 100.0)
    dn_mult = 1.0 - (down_pct / 100.0)

    for sym, grp in prices_df.groupby("symbol", sort=False):
        if len(grp) < 40 + horizon:
            continue
        df = grp.reset_index(drop=True)
        # Filter obvious corrupt zero/negative prices
        if (df["close"] <= 0).any():
            df = df[df["close"] > 0].reset_index(drop=True)
        if len(df) < 40 + horizon:
            continue

        df = NepseTechnicalEngine.enrich_dataframe(df)

        close = df["close"].to_numpy(dtype=np.float64)
        open_p = df["open"].to_numpy(dtype=np.float64)
        high = df["high"].to_numpy(dtype=np.float64)
        low = df["low"].to_numpy(dtype=np.float64)
        vol = df["volume"].to_numpy(dtype=np.float64)

        n = len(df)
        ret_1d = np.zeros(n)
        ret_1d[1:] = ((close[1:] - close[:-1]) / np.maximum(close[:-1], 1e-9)) * 100.0
        ret_5d = np.zeros(n)
        ret_5d[5:] = ((close[5:] - close[:-5]) / np.maximum(close[:-5], 1e-9)) * 100.0
        ret_20d = np.zeros(n)
        ret_20d[20:] = ((close[20:] - close[:-20]) / np.maximum(close[:-20], 1e-9)) * 100.0

        candle_range = np.maximum(high - low, 1e-9)
        body_ratio = (close - open_p) / candle_range
        upper_wick = (high - np.maximum(open_p, close)) / candle_range
        lower_wick = (np.minimum(open_p, close) - low) / candle_range

        prev_c = np.roll(close, 1)
        prev_c[0] = close[0]
        tr = np.maximum.reduce([np.abs(high - low), np.abs(high - prev_c), np.abs(low - prev_c)])
        atr_14 = pd.Series(tr).rolling(14, min_periods=5).mean().to_numpy()
        atr_pct_14 = np.clip((atr_14 / np.maximum(close, 1e-9)) * 100.0, 0.0, 20.0)

        sma20 = df["sma_20"].to_numpy(dtype=np.float64) if "sma_20" in df.columns else pd.Series(close).rolling(20, min_periods=5).mean().to_numpy(dtype=np.float64)
        sma50 = df["sma_50"].to_numpy(dtype=np.float64)
        sma200 = df["sma_200"].to_numpy(dtype=np.float64)
        d20 = np.where((sma20 > 0) & np.isfinite(sma20), ((close - sma20) / sma20) * 100.0, 0.0)
        d50 = np.where((sma50 > 0) & np.isfinite(sma50), ((close - sma50) / sma50) * 100.0, 0.0)
        d200 = np.where((sma200 > 0) & np.isfinite(sma200), ((close - sma200) / sma200) * 100.0, 0.0)

        rsi_14 = np.nan_to_num(df["rsi_14"].to_numpy(dtype=np.float64), nan=50.0)
        vol_z = np.nan_to_num(df["vol_zscore"].to_numpy(dtype=np.float64), nan=0.0)
        vol_mean = np.nan_to_num(df["vol_mean_20"].to_numpy(dtype=np.float64), nan=0.0)
        vol_ratio = np.clip(np.divide(vol, vol_mean, out=np.ones_like(vol), where=vol_mean > 0), 0.0, 10.0)

        dates = df["date"].astype(str).str[:10].to_numpy()
        fg = np.array([float(psych_map.get(d, 50.0)) for d in dates], dtype=np.float64)

        # Triple-barrier labeling over future window [i+1 .. i+horizon]
        usable = n - horizon
        labels = np.full(usable, CLASS_TO_IDX["HOLD"], dtype=np.int64)
        fwd_ret = np.zeros(usable, dtype=np.float64)

        for i in range(25, usable):
            c0 = close[i]
            if vol[i] < min_volume or abs(ret_1d[i]) >= 9.9 or c0 <= 0:
                labels[i] = -1
                continue
            fut_c = close[i + horizon]
            ret_pct = ((fut_c - c0) / c0) * 100.0
            fwd_ret[i] = ret_pct

            # Balanced close-to-close forward return labeling (prevents intraday wick noise)
            if ret_pct >= up_pct:
                labels[i] = CLASS_TO_IDX["BUY"]
            elif ret_pct <= -down_pct:
                labels[i] = CLASS_TO_IDX["SELL"]
            else:
                labels[i] = CLASS_TO_IDX["HOLD"]

        valid_mask = np.zeros(usable, dtype=bool)
        valid_mask[25:usable] = labels[25:usable] >= 0
        if not valid_mask.any():
            continue

        idx = np.where(valid_mask)[0]
        oversold_vol_x = np.maximum(0.0, (35.0 - rsi_14[idx]) / 15.0) * np.maximum(0.0, vol_z[idx])
        breakout_vol_x = (
            np.maximum(0.0, ret_1d[idx] / 5.0)
            * np.maximum(0.0, vol_z[idx])
            * (d20[idx] > 0).astype(np.float64)
        )
        overbought_flag = np.maximum(0.0, (rsi_14[idx] - 70.0) / 15.0)

        rows_out.append(
            pd.DataFrame(
                {
                    "symbol": sym,
                    "date": dates[idx],
                    "ret_1d": np.clip(ret_1d[idx], -15.0, 15.0),
                    "ret_5d": np.clip(ret_5d[idx], -35.0, 35.0),
                    "ret_20d": np.clip(ret_20d[idx], -60.0, 60.0),
                    "rsi_14": rsi_14[idx],
                    "vol_zscore": np.clip(vol_z[idx], -5.0, 10.0),
                    "vol_ratio_20": vol_ratio[idx],
                    "dist_sma20_pct": np.clip(d20[idx], -40.0, 40.0),
                    "dist_sma50_pct": np.clip(d50[idx], -50.0, 50.0),
                    "dist_sma200_pct": np.clip(d200[idx], -60.0, 60.0),
                    "body_ratio": body_ratio[idx],
                    "upper_wick_ratio": upper_wick[idx],
                    "lower_wick_ratio": lower_wick[idx],
                    "atr_pct_14": atr_pct_14[idx],
                    "fear_greed_index": fg[idx],
                    "oversold_vol_x": oversold_vol_x,
                    "breakout_vol_x": breakout_vol_x,
                    "overbought_flag": overbought_flag,
                    "label": labels[idx],
                    "fwd_ret_pct": np.clip(fwd_ret[idx], -40.0, 60.0),
                }
            )
        )

    if not rows_out:
        return pd.DataFrame()

    full = pd.concat(rows_out, ignore_index=True)
    full.sort_values(["date", "symbol"], inplace=True, kind="mergesort")
    full.reset_index(drop=True, inplace=True)
    return full


class CalibratedNepseModel:
    """
    L2-regularized multinomial logistic model with temperature scaling.
    Serializes to compact JSON (~4 KB) and plugs directly into `NepseDecisionEngine`.
    """

    def __init__(
        self,
        weights: Optional[np.ndarray] = None,
        bias: Optional[np.ndarray] = None,
        mean: Optional[np.ndarray] = None,
        std: Optional[np.ndarray] = None,
        temperature: float = 1.0,
        metrics: Optional[Dict[str, Any]] = None,
    ):
        self.weights = weights
        self.bias = bias
        self.mean = mean
        self.std = std
        self.temperature = float(temperature)
        self.metrics = metrics or {}

    def _standardize(self, X: np.ndarray) -> np.ndarray:
        return (X - self.mean) / self.std

    def predict_proba_matrix(self, X: np.ndarray) -> np.ndarray:
        Xs = self._standardize(X)
        logits = (Xs @ self.weights + self.bias) / max(self.temperature, 0.05)
        return _softmax_matrix(logits)

    def predict_proba(self, features: Dict[str, float]) -> Dict[str, float]:
        vec = features_dict_to_vector(features).reshape(1, -1)
        probs = self.predict_proba_matrix(vec)[0]
        return {
            "BUY": round(float(probs[0]), 4),
            "HOLD": round(float(probs[1]), 4),
            "SELL": round(float(probs[2]), 4),
        }

    predict_proba_dict = predict_proba

    def fit_walk_forward(
        self,
        dataset: pd.DataFrame,
        l2_reg: float = 1.0,
    ) -> Dict[str, Any]:
        """
        Strict chronological split:
          - 65% Train (fits standardization + L2 multinomial weights)
          - 15% Calibration (fits temperature scalar T to minimize log-loss)
          - 20% Out-of-Sample Test (evaluates Brier score, log-loss, threshold win-rates)
        """
        if dataset.empty or len(dataset) < 200:
            raise ValueError("Not enough labeled samples for walk-forward training.")

        X_all = dataset[FEATURE_NAMES].to_numpy(dtype=np.float64)
        y_all = dataset["label"].to_numpy(dtype=np.int64)
        fwd_all = dataset["fwd_ret_pct"].to_numpy(dtype=np.float64)
        dates = dataset["date"].to_numpy()

        n = len(dataset)
        i_cal = int(n * 0.65)
        i_test = int(n * 0.80)

        X_tr, y_tr = X_all[:i_cal], y_all[:i_cal]
        X_cal, y_cal = X_all[i_cal:i_test], y_all[i_cal:i_test]
        X_te, y_te, fwd_te = X_all[i_test:], y_all[i_test:], fwd_all[i_test:]

        self.mean = np.mean(X_tr, axis=0)
        self.std = np.where(np.std(X_tr, axis=0) > 1e-8, np.std(X_tr, axis=0), 1.0)

        X_tr_s = self._standardize(X_tr)
        X_cal_s = self._standardize(X_cal)

        n_feat = X_tr_s.shape[1]
        n_cls = len(CLASSES)
        onehot_tr = np.zeros((len(y_tr), n_cls), dtype=np.float64)
        onehot_tr[np.arange(len(y_tr)), y_tr] = 1.0

        def loss_and_grad(params: np.ndarray) -> Tuple[float, np.ndarray]:
            W = params[: n_feat * n_cls].reshape(n_feat, n_cls)
            b = params[n_feat * n_cls :]
            logits = X_tr_s @ W + b
            probs = _softmax_matrix(logits)
            eps = 1e-12
            nll = -np.mean(np.log(np.clip(probs[np.arange(len(y_tr)), y_tr], eps, 1.0)))
            reg = 0.5 * (l2_reg / len(y_tr)) * float(np.sum(W * W))
            diff = (probs - onehot_tr) / len(y_tr)
            grad_W = (X_tr_s.T @ diff) + (l2_reg / len(y_tr)) * W
            grad_b = np.sum(diff, axis=0)
            return nll + reg, np.concatenate([grad_W.ravel(), grad_b])

        init_params = np.zeros(n_feat * n_cls + n_cls, dtype=np.float64)
        res = minimize(loss_and_grad, init_params, jac=True, method="L-BFGS-B", options={"maxiter": 300})
        self.weights = res.x[: n_feat * n_cls].reshape(n_feat, n_cls)
        self.bias = res.x[n_feat * n_cls :]

        # Temperature scaling on chronological calibration split
        cal_logits = X_cal_s @ self.weights + self.bias

        def temp_loss(t_arr: np.ndarray) -> float:
            t = float(t_arr[0])
            p = _softmax_matrix(cal_logits / t)
            return _multiclass_logloss(p, y_cal)

        t_res = minimize(temp_loss, np.array([1.0]), bounds=[(0.25, 5.0)], method="L-BFGS-B")
        self.temperature = round(float(t_res.x[0]), 4)

        # Out-of-sample evaluation
        probs_te = self.predict_proba_matrix(X_te)
        preds_te = np.argmax(probs_te, axis=1)

        # Baseline (always predict train class priors)
        priors = np.bincount(y_tr, minlength=n_cls) / len(y_tr)
        base_probs = np.tile(priors, (len(y_te), 1))

        buy_p = probs_te[:, 0]
        sell_p = probs_te[:, 2]
        thresholds = {}
        for th in (0.45, 0.55, 0.65):
            mask = buy_p >= th
            cnt = int(np.sum(mask))
            thresholds[f"buy_ge_{int(th*100)}"] = {
                "count": cnt,
                "hit_rate": round(float(np.mean(y_te[mask] == 0)), 4) if cnt else 0.0,
                "avg_10d_ret_pct": round(float(np.mean(fwd_te[mask])), 3) if cnt else 0.0,
            }
        for th in (0.45, 0.55):
            mask = sell_p >= th
            cnt = int(np.sum(mask))
            thresholds[f"sell_ge_{int(th*100)}"] = {
                "count": cnt,
                "hit_rate": round(float(np.mean(y_te[mask] == 2)), 4) if cnt else 0.0,
                "avg_10d_ret_pct": round(float(np.mean(fwd_te[mask])), 3) if cnt else 0.0,
            }

        self.metrics = {
            "total_samples": int(n),
            "train_range": [str(dates[0]), str(dates[i_cal - 1])],
            "cal_range": [str(dates[i_cal]), str(dates[i_test - 1])],
            "test_range": [str(dates[i_test]), str(dates[-1])],
            "temperature": self.temperature,
            "test_accuracy": round(float(np.mean(preds_te == y_te)), 4),
            "test_brier": round(_multiclass_brier(probs_te, y_te), 4),
            "baseline_brier": round(_multiclass_brier(base_probs, y_te), 4),
            "test_logloss": round(_multiclass_logloss(probs_te, y_te), 4),
            "baseline_logloss": round(_multiclass_logloss(base_probs, y_te), 4),
            "class_priors_train": {CLASSES[i]: round(float(priors[i]), 4) for i in range(n_cls)},
            "thresholds": thresholds,
        }
        return self.metrics

    def save(self, path: Path = DEFAULT_MODEL_PATH) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": "1.0",
            "classes": CLASSES,
            "feature_names": FEATURE_NAMES,
            "weights": self.weights.tolist(),
            "bias": self.bias.tolist(),
            "mean": self.mean.tolist(),
            "std": self.std.tolist(),
            "temperature": self.temperature,
            "metrics": self.metrics,
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path = DEFAULT_MODEL_PATH) -> Optional["CalibratedNepseModel"]:
        path = Path(path)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("feature_names") != FEATURE_NAMES:
                return None
            return cls(
                weights=np.asarray(data["weights"], dtype=np.float64),
                bias=np.asarray(data["bias"], dtype=np.float64),
                mean=np.asarray(data["mean"], dtype=np.float64),
                std=np.asarray(data["std"], dtype=np.float64),
                temperature=float(data.get("temperature", 1.0)),
                metrics=data.get("metrics", {}),
            )
        except Exception:
            return None


def train_and_save_from_db(
    db_path: Path = DB_PATH,
    out_path: Path = DEFAULT_MODEL_PATH,
    horizon_days: int = 5,
    up_threshold: float = 0.035,
    down_threshold: float = -0.035,
    enforce_champion_gate: bool = True,
    max_brier_regression: float = 0.002,
) -> CalibratedNepseModel:
    """
    Builds balanced close-to-close dataset from SQLite, walk-forward trains,
    and applies a champion/challenger guardrail so a worse challenger never
    overwrites a better deployed model.
    """
    ds = build_triple_barrier_dataset(
        db_path=db_path,
        horizon=horizon_days,
        up_pct=abs(up_threshold) * 100.0,
        down_pct=abs(down_threshold) * 100.0,
    )
    challenger = CalibratedNepseModel()
    challenger.fit_walk_forward(ds)

    champion = CalibratedNepseModel.load(out_path) if enforce_champion_gate else None
    if champion is not None and "test_brier" in champion.metrics:
        champ_brier = float(champion.metrics["test_brier"])
        chall_brier = float(challenger.metrics.get("test_brier", 1.0))
        if chall_brier > champ_brier + max_brier_regression:
            champion.metrics["champion_kept"] = True
            champion.metrics["rejected_challenger_brier"] = chall_brier
            return champion

    challenger.metrics["champion_kept"] = False
    challenger.save(out_path)
    return challenger
