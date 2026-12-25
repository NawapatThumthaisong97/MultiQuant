"""Compare a paper run with a backtest over the same candles, against the agreed pass criteria."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import polars as pl

from src.layer1_connectivity.binance_rest import BAR_MS, futures_frame
from src.layer2_alpha.backtest import BacktestEngine

PRESET = "P6_MTF_SQUEEZE_CHAMPION"
WARMUP_BARS = 1500


def compare(
    log: list[dict[str, Any]],
    truth: pl.DataFrame,
    backtest_trades: list[dict[str, Any]],
    initial_capital: float,
) -> dict[str, Any]:
    """`truth` has timestamp_ms and signal for every candle; trades carry entry_ms, side, price."""
    candles = {e["bar_ms"]: e for e in log if e["event"] == "candle"}
    first, last = min(candles), max(candles)
    expected = dict(
        truth.filter(pl.col("timestamp_ms").is_between(first, last))
        .select("timestamp_ms", "signal")
        .iter_rows()
    )
    shared = [t for t in expected if t in candles]
    mismatches = [t for t in shared if candles[t]["signal"] != expected[t]]
    signals = [t for t in shared if candles[t]["signal"] or expected[t]]

    live = {
        (e["bar_ms"], e["side"]): e["price"]
        for e in log
        if e["event"] == "fill" and e["kind"] == "open"
    }
    back = {(t["entry_ms"], t["side"]): t["entry_price"] for t in backtest_trades}
    both = live.keys() & back.keys()

    # Rebuild equity from the raw fills and funding, independent of the runner's own tracker.
    end = max(i for i, e in enumerate(log) if e["event"] == "candle")
    cash, qty = initial_capital, 0.0
    for e in log[:end]:
        if e["event"] == "fill":
            signed = e["quantity"] if e["order_side"] == "BUY" else -e["quantity"]
            qty += signed
            cash -= signed * e["price"] + e["fee"]
        elif e["event"] == "funding":
            cash -= e["cost"]
    return {
        "first_ms": first,
        "last_ms": last,
        "candle_coverage_pct": 100.0 * len(shared) / len(expected),
        "recovered_candles": sum(e["recovered"] for e in candles.values()),
        "signals": len(signals),
        "signal_match_pct": 100.0 * (1 - len(mismatches) / len(signals)) if signals else 100.0,
        "signal_mismatches": mismatches,
        "entries_matched": len(both),
        "entries_only_live": sorted(live.keys() - back.keys()),
        "entries_only_backtest": sorted(back.keys() - live.keys()),
        "max_entry_diff_bps": max((abs(live[k] / back[k] - 1) * 1e4 for k in both), default=0.0),
        "equity": log[end]["equity"],
        "equity_gap": log[end]["equity"] - (cash + qty * log[end]["close"]),
        "errors": sum(e["event"] in ("error", "feed_stale") for e in log),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol", help="BTCUSDT or XAUUSDT")
    parser.add_argument("--run-dir", type=Path)
    args = parser.parse_args()
    symbol = args.symbol.upper()
    run_dir = args.run_dir or PROJECT_ROOT / "data" / "paper" / symbol

    lines = (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    log = [json.loads(line) for line in lines]
    capital = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))["initial_capital"]
    times = [e["bar_ms"] for e in log if e["event"] == "candle"]
    if not times:
        sys.exit("No closed candle recorded yet")

    engine = BacktestEngine(initial_capital=capital)
    frame = futures_frame(symbol, min(times) - WARMUP_BARS * BAR_MS, max(times) + BAR_MS)
    prepared = engine.prepare_5m_preset_signals(frame)
    # The engine never trades its first row, so start one candle early.
    window = prepared.filter(pl.col("timestamp_ms") >= min(times) - BAR_MS)
    metrics = engine.run_5m_preset(window, PRESET, "same period")
    ms = dict(window.select("timestamp", "timestamp_ms").iter_rows())
    entries = metrics.trades + ([metrics.open_trade] if metrics.open_trade else [])
    trades = [{**t, "entry_ms": ms[t["entry_time"]]} for t in entries]
    r = compare(
        log, prepared.select("timestamp_ms", pl.col(PRESET).alias("signal")), trades, capital
    )

    checks = {
        "candles >= 99.5%": r["candle_coverage_pct"] >= 99.5,
        "signals match >= 95%": r["signal_match_pct"] >= 95.0,
        "entry within 5 bps": r["max_entry_diff_bps"] <= 5.0,
        "equity gap <= $0.01": abs(r["equity_gap"]) <= 0.01,
    }
    for key, value in r.items():
        print(f"{key:<24} {value}")
    print(f"{'backtest equity':<24} {metrics.final_equity}\n")
    for name, ok in checks.items():
        print(f"{'PASS' if ok else 'FAIL'}  {name}")


if __name__ == "__main__":
    main()
