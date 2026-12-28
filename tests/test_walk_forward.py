"""Walk-forward picks parameters on training data only, and fills stay realistic."""

from dataclasses import replace
from datetime import datetime, timedelta

import numpy as np
import polars as pl
import pytest

from src.layer2_alpha.backtest import BacktestEngine
from src.layer2_alpha.presets import DEFAULT_PARAMS, compute_preset_features
from src.layer2_alpha.walk_forward import (
    DEFAULT_CANDIDATE,
    Candidate,
    Fold,
    _run,
    bootstrap_mean_ci,
    r_multiples,
    walk_forward,
    yearly_folds,
)
from tests.test_live_pipeline import breakout_rows

START = datetime(2026, 1, 1)


def test_stop_gapped_through_fills_at_the_open():
    n = 30
    df = pl.DataFrame(
        {
            "timestamp": [START + timedelta(minutes=5 * i) for i in range(n)],
            "open": [100.0] * 20 + [80.0] + [80.0] * 9,  # bar 20 opens far below the stop
            "high": [100.0] * 20 + [81.0] * 10,
            "low": [100.0] * 20 + [79.0] * 10,
            "close": [100.0] * 20 + [80.0] * 10,
            "atr_14": [0.1] * n,
            "sig": [0, 1] + [0] * (n - 2),
        }
    )
    engine = BacktestEngine(initial_capital=10_000.0, taker_fee_pct=0.0, slippage_bps=0.0)
    (trade,) = engine.run_5m_preset(df, "sig", "x").trades
    assert (trade["reason"], trade["exit_price"]) == ("SL", 80.0)
    # Planned risk was 1.5% of 100 per unit; the gap made it a 20-point loss.
    assert trade["pnl"] / trade["risk_usd"] == pytest.approx(-20.0 / 1.5)


def test_3tier_trade_pnl_includes_both_fees():
    # Drift down, then a steady rise: one golden cross, the target is hit, no later cross.
    prices = [100.0 - 0.1 * i for i in range(60)] + [94.0 + 0.5 * i for i in range(1, 80)]
    df = pl.DataFrame(
        {
            "timestamp": list(range(len(prices))),
            "open": prices,
            "high": prices,
            "low": prices,
            "close": prices,
            "volume": [1.0] * len(prices),
        }
    )
    engine = BacktestEngine(initial_capital=10_000.0, atr_multiplier=1.0, risk_reward_ratio=1.0)
    m, _ = engine.run(df, use_trend_filter=False, use_volatility_filter=False)
    assert m.total_trades == 1 and m.total_fees_paid > 0
    # Flat at the end, so the trades' PnL must explain the whole equity change, fees included
    assert m.trades[0]["pnl"] == pytest.approx(m.final_equity - 10_000.0, abs=0.01)


def test_unknown_open_interest_never_confirms_a_trade():
    df = pl.DataFrame(
        {
            "timestamp": list(range(30)),
            "open": [1.0] * 30,
            "high": [1.0] * 30,
            "low": [1.0] * 30,
            "close": [1.0] * 30,
            "volume": [1.0] * 30,
            "open_interest": [None] * 30,
            "funding_rate": [None] * 30,
        },
        schema_overrides={"open_interest": pl.Float64, "funding_rate": pl.Float64},
    )
    calc = BacktestEngine()._prepare_indicators(df, 9, 21, 50)
    for col in ("oi_expansion_ok", "funding_safe_ok"):
        assert calc[col].null_count() == 0 and not calc[col].any(), col


def test_3tier_fetch_leaves_unreported_open_interest_unknown(monkeypatch):
    import io
    import json

    import scripts.run_backtest as rb

    hour = 3_600_000
    klines = [[i * hour, "1", "1", "1", "1", "10", 0, 0, 0, "5"] for i in range(10)]
    oi = [{"timestamp": i * hour, "sumOpenInterest": "123"} for i in range(6, 10)]
    funding = [{"fundingTime": 8 * hour, "fundingRate": "0.0002"}]

    def fake_urlopen(req, timeout):
        url = req.full_url
        body = klines if "klines" in url else oi if "openInterest" in url else funding
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(rb.urllib.request, "urlopen", fake_urlopen)
    df = rb.fetch_comprehensive_binance_data(total_candles=10)
    assert df["open_interest"].to_list() == [None] * 6 + [123.0] * 4
    assert df["funding_rate"].to_list() == [None] * 8 + [0.0002] * 2


def test_yearly_folds_train_before_test():
    folds = yearly_folds([2023, 2024, 2025], train_years=1)
    assert [(f.train_start.year, f.test_start.year) for f in folds] == [(2023, 2024), (2024, 2025)]
    assert all(f.train_end == f.test_start for f in folds)
    with pytest.raises(ValueError):
        yearly_folds([2023, 2025], train_years=1)


def candles() -> pl.DataFrame:
    rows = breakout_rows() + breakout_rows()  # two copies, shifted in time below
    for i, r in enumerate(rows):
        r["timestamp"] = (START + timedelta(minutes=5 * i)).replace(tzinfo=None)
    return pl.DataFrame(rows)


def test_walk_forward_chooses_on_train_and_reports_test_unchanged():
    df = candles()
    mid = df["timestamp"][420]
    fold = Fold(df["timestamp"][0], mid, mid, df["timestamp"][-1] + timedelta(minutes=5))
    grid = [
        Candidate(params=replace(DEFAULT_PARAMS, rvol_threshold=r), rr_ratio=rr, cooldown_bars=1)
        for r in (1.5, 3.0)
        for rr in (1.0, 3.0)
    ]
    report = walk_forward(df, [fold], grid=grid, initial_capital=10_000.0, min_trades=1)
    (res,) = report.folds
    assert res.candidates_tried == len(grid) + 1  # the published P6 values are added
    assert res.chosen in grid + [DEFAULT_CANDIDATE]

    feats = compute_preset_features(df)
    train = feats.filter(pl.col("timestamp") < mid)
    test = feats.filter(pl.col("timestamp") >= mid)
    engine = BacktestEngine(initial_capital=10_000.0)
    on_train = [_run(engine, train, c, True) for c in grid + [DEFAULT_CANDIDATE]]
    best = max(on_train, key=lambda m: (m.total_trades >= 1, m.total_return_pct))
    assert res.train == best
    assert res.test == _run(engine, test, res.chosen, True)
    assert res.baseline_test == _run(engine, test, DEFAULT_CANDIDATE, True)
    summary = report.to_dict()
    assert summary["walk_forward"]["folds"] == 1


def test_r_multiples_and_bootstrap_interval():
    trades = [{"pnl": 2.0, "risk_usd": 1.0}, {"pnl": -1.0, "risk_usd": 1.0}, {"pnl": 1.0}]
    np.testing.assert_allclose(r_multiples(trades), [2.0, -1.0])
    lo, hi = bootstrap_mean_ci(np.array([0.5] * 10))
    assert lo == hi == pytest.approx(0.5)
    lo, hi = bootstrap_mean_ci(np.random.default_rng(1).normal(0.0, 1.0, 500))
    assert lo < 0.0 < hi
