"""
CLI trainer & walk-forward calibration validator for the NEPSE Probabilistic Model.
Run: python3 train_probability_model.py
"""
import argparse
import json
from pathlib import Path

from config import DB_PATH
from model.probabilistic_model import (
    CalibratedNepseModel,
    DEFAULT_MODEL_PATH,
    build_triple_barrier_dataset,
)


def main():
    parser = argparse.ArgumentParser(description="Train & calibrate NEPSE probabilistic decision model")
    parser.add_argument("--db", type=Path, default=DB_PATH, help="Path to nepse_cache.db")
    parser.add_argument("--out", type=Path, default=DEFAULT_MODEL_PATH, help="Output JSON model path")
    parser.add_argument("--horizon", type=int, default=10, help="Forward trading days (default: 10)")
    parser.add_argument("--up-pct", type=float, default=5.0, help="Upper BUY barrier %% (default: 5.0)")
    parser.add_argument("--down-pct", type=float, default=3.5, help="Lower SELL barrier %% (default: 3.5)")
    args = parser.parse_args()

    print(f"Building triple-barrier dataset from {args.db} (horizon={args.horizon}d, +{args.up_pct}% / -{args.down_pct}%)...")
    dataset = build_triple_barrier_dataset(
        db_path=args.db,
        horizon=args.horizon,
        up_pct=args.up_pct,
        down_pct=args.down_pct,
    )
    print(f"Built {len(dataset):,} labeled samples across {dataset['symbol'].nunique()} tickers.")

    model = CalibratedNepseModel()
    metrics = model.fit_walk_forward(dataset)
    saved = model.save(args.out)

    print("\n=== WALK-FORWARD OUT-OF-SAMPLE CALIBRATION REPORT ===")
    print(json.dumps(metrics, indent=2))
    print(f"\nSaved calibrated model to: {saved}")


if __name__ == "__main__":
    main()
