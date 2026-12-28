"""
Walk-forward test of the P6 preset on Binance USD-M futures 5m candles.

For each year after the first `--train-years`, the best of the parameter grid on
the training years is run unchanged on that year. The report compares those
out-of-sample results with the published P6 values on the same years.

    python scripts/walk_forward.py --symbol BTCUSDT --years 2023 2024 2025 2026

Candles are cached under data/ by scripts/run_backtest.py; the JSON report records
a SHA-256 of each cache file so a result can be tied to the exact data used.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import polars as pl  # noqa: E402

from scripts.run_backtest import load_year_5m  # noqa: E402
from src.layer2_alpha.walk_forward import (  # noqa: E402
    WalkForwardReport,
    walk_forward,
    yearly_folds,
)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def print_report(report: WalkForwardReport, symbol: str) -> None:
    print("\n" + "=" * 100)
    print(f"WALK-FORWARD P6: {symbol} (parameters chosen on the training years only)")
    print("=" * 100)
    print(
        f"{'Test year':<10} | {'Chosen on train':<55} | {'Train %':>8} | "
        f"{'Test %':>7} | {'Trades':>6} | {'P6 %':>6}"
    )
    print("-" * 100)
    for f in report.folds:
        print(
            f"{f.fold.test_start.year:<10} | {f.chosen.label():<55} | "
            f"{f.train.total_return_pct:>+7.1f}% | {f.test.total_return_pct:>+6.1f}% | "
            f"{f.test.total_trades:>6d} | {f.baseline_test.total_return_pct:>+5.1f}%"
        )
    print("-" * 100)
    for name, s in (
        ("Walk-forward", report.summary()),
        ("Published P6", report.summary(baseline=True)),
    ):
        lo, hi = s["mean_r_ci95"]
        print(
            f"{name:<13}: compounded test return {s['test_return_pct']:+.1f}% over "
            f"{s['folds']} years, {s['test_trades']} trades, mean {s['mean_r']:+.3f}R "
            f"(95% CI {lo:+.3f} to {hi:+.3f}), positive years {s['positive_test_folds']}"
        )
    print("An edge needs the whole 95% interval above 0R.")
    print("=" * 100)


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-forward test of the P6 preset")
    parser.add_argument("--symbol", default="BTCUSDT")
    parser.add_argument("--years", type=int, nargs="+", default=[2023, 2024, 2025, 2026])
    parser.add_argument("--train-years", type=int, default=1)
    parser.add_argument("--capital", type=float, default=50.0)
    parser.add_argument("--min-trades", type=int, default=20)
    parser.add_argument("--refresh", action="store_true", help="Re-download cached candles")
    args = parser.parse_args()

    frames = [load_year_5m(args.symbol, y, force_refresh=args.refresh) for y in args.years]
    candles = pl.concat(frames, how="diagonal_relaxed").sort("timestamp")
    folds = yearly_folds(args.years, args.train_years)
    report = walk_forward(
        candles, folds, initial_capital=args.capital, min_trades=args.min_trades
    )
    print_report(report, args.symbol)

    caches = {
        str(y): PROJECT_ROOT / "data" / f"{args.symbol.lower()}_perp_5m_{y}.parquet"
        for y in args.years
    }
    out = {
        "symbol": args.symbol,
        "generated_at": datetime.now(UTC).isoformat(),
        "train_years": args.train_years,
        "data_sha256": {y: sha256(p) for y, p in caches.items() if p.exists()},
        **report.to_dict(),
    }
    out_path = PROJECT_ROOT / "data" / "walk_forward" / f"{args.symbol.lower()}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
    print(f"Saved {out_path}")


if __name__ == "__main__":
    main()
