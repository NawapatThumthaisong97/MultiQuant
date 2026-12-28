"""
Walk-forward evaluation for the 5-minute presets.

Each fold picks the best parameter set on a training window, then runs that set,
unchanged, on the following test window. Only test-window results say anything
about an edge, because the training window is where the parameters were chosen.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Any

import numpy as np
import polars as pl

from src.layer2_alpha.backtest import BacktestEngine, BacktestMetrics
from src.layer2_alpha.presets import (
    DEFAULT_PARAMS,
    P6_COLUMN,
    PresetParams,
    compute_preset_features,
    preset_conditions,
)


@dataclass(frozen=True)
class Candidate:
    """One parameter set: signal thresholds plus the exit rules of `run_5m_preset`."""

    params: PresetParams = DEFAULT_PARAMS
    atr_mult: float = 4.5
    rr_ratio: float = 3.0
    min_stop_pct: float = 0.015
    cooldown_bars: int = 72

    def label(self) -> str:
        p = self.params
        return (
            f"rvol>={p.rvol_threshold:g} taker>={p.taker_ratio_threshold:g} "
            f"squeeze<{p.squeeze_ratio:g} stop={self.atr_mult:g}ATR rr={self.rr_ratio:g}"
        )


DEFAULT_CANDIDATE = Candidate()


def default_grid() -> list[Candidate]:
    """36 candidates around the published P6 values. The default is always included."""
    grid = []
    for rvol, taker, squeeze, rr in itertools.product(
        (1.5, 2.0, 2.5), (0.55, 0.58, 0.62), (0.75, 0.85), (2.0, 3.0)
    ):
        params = replace(
            DEFAULT_PARAMS, rvol_threshold=rvol, taker_ratio_threshold=taker, squeeze_ratio=squeeze
        )
        grid.append(Candidate(params=params, rr_ratio=rr))
    return grid


@dataclass(frozen=True)
class Fold:
    train_start: datetime
    train_end: datetime  # exclusive
    test_start: datetime
    test_end: datetime  # exclusive


def yearly_folds(years: Sequence[int], train_years: int = 1) -> list[Fold]:
    """Train on `train_years` calendar years, test on the next one, step one year."""
    ys = sorted(years)
    folds = []
    for i in range(train_years, len(ys)):
        test = ys[i]
        if ys[i - train_years : i] != list(range(test - train_years, test)):
            raise ValueError(f"Years must be consecutive before {test}: {ys}")
        folds.append(
            Fold(
                train_start=datetime(test - train_years, 1, 1),
                train_end=datetime(test, 1, 1),
                test_start=datetime(test, 1, 1),
                test_end=datetime(test + 1, 1, 1),
            )
        )
    return folds


@dataclass
class FoldResult:
    fold: Fold
    chosen: Candidate
    train: BacktestMetrics
    test: BacktestMetrics
    baseline_test: BacktestMetrics  # The published P6 values on the same test window
    candidates_tried: int


@dataclass
class WalkForwardReport:
    folds: list[FoldResult] = field(default_factory=list)

    def test_trades(self, baseline: bool = False) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for f in self.folds:
            out.extend((f.baseline_test if baseline else f.test).trades)
        return out

    def compounded_test_return_pct(self, baseline: bool = False) -> float:
        growth = 1.0
        for f in self.folds:
            m = f.baseline_test if baseline else f.test
            growth *= 1.0 + m.total_return_pct / 100.0
        return (growth - 1.0) * 100.0

    def summary(self, baseline: bool = False, seed: int = 0) -> dict[str, Any]:
        r = r_multiples(self.test_trades(baseline))
        lo, hi = bootstrap_mean_ci(r, seed=seed)
        return {
            "test_return_pct": round(self.compounded_test_return_pct(baseline), 2),
            "test_trades": len(r),
            "mean_r": round(float(np.mean(r)), 3) if len(r) else 0.0,
            "mean_r_ci95": [round(lo, 3), round(hi, 3)],
            "positive_test_folds": sum(
                1
                for f in self.folds
                if (f.baseline_test if baseline else f.test).total_return_pct > 0
            ),
            "folds": len(self.folds),
        }

    def to_dict(self) -> dict[str, Any]:
        def metrics(m: BacktestMetrics) -> dict[str, Any]:
            d = asdict(m)
            d.pop("trades")
            return d

        return {
            "folds": [
                {
                    "train": [f.fold.train_start.isoformat(), f.fold.train_end.isoformat()],
                    "test": [f.fold.test_start.isoformat(), f.fold.test_end.isoformat()],
                    "chosen": f.chosen.label(),
                    "candidates_tried": f.candidates_tried,
                    "train_metrics": metrics(f.train),
                    "test_metrics": metrics(f.test),
                    "baseline_test_metrics": metrics(f.baseline_test),
                }
                for f in self.folds
            ],
            "walk_forward": self.summary(),
            "published_p6": self.summary(baseline=True),
        }


def r_multiples(trades: Iterable[dict[str, Any]]) -> np.ndarray:
    """Net PnL of each trade in units of its planned risk (1R = loss at the stop)."""
    return np.array([t["pnl"] / t["risk_usd"] for t in trades if t.get("risk_usd", 0) > 0])


def bootstrap_mean_ci(
    values: np.ndarray, n_resamples: int = 5000, alpha: float = 0.05, seed: int = 0
) -> tuple[float, float]:
    """Percentile bootstrap interval for the mean. (0, 0) with fewer than two values."""
    if len(values) < 2:
        return 0.0, 0.0
    rng = np.random.default_rng(seed)
    means = rng.choice(values, size=(n_resamples, len(values)), replace=True).mean(axis=1)
    return float(np.quantile(means, alpha / 2)), float(np.quantile(means, 1 - alpha / 2))


def _window(features: pl.DataFrame, start: datetime, end: datetime) -> pl.DataFrame:
    return features.filter((pl.col("timestamp") >= start) & (pl.col("timestamp") < end))


def _score(m: BacktestMetrics, min_trades: int) -> tuple[int, float]:
    """Rank by net return, but a set with too few trades loses to any set with enough."""
    return (1 if m.total_trades >= min_trades else 0, m.total_return_pct)


def _run(
    engine: BacktestEngine, features: pl.DataFrame, cand: Candidate, has_taker: bool
) -> BacktestMetrics:
    long_c, short_c = preset_conditions(cand.params, has_taker_flow=has_taker)[P6_COLUMN]
    frame = features.with_columns(
        pl.when(long_c.fill_null(False))
        .then(1)
        .when(short_c.fill_null(False))
        .then(-1)
        .otherwise(0)
        .alias("wf_signal")
    )
    return engine.run_5m_preset(
        frame,
        preset_col="wf_signal",
        strategy_name=cand.label(),
        min_stop_pct=cand.min_stop_pct,
        atr_mult=cand.atr_mult,
        rr_ratio=cand.rr_ratio,
        cooldown_bars=cand.cooldown_bars,
    )


def walk_forward(
    candles: pl.DataFrame,
    folds: Sequence[Fold],
    grid: Sequence[Candidate] | None = None,
    initial_capital: float = 50.0,
    min_trades: int = 20,
) -> WalkForwardReport:
    """
    `candles` holds the whole history (timestamp, open, high, low, close, volume,
    taker_buy_volume and optionally funding_per_unit). Indicators are computed once
    over all of it; they only look back, so a window's values do not depend on
    later candles. Candidates differ only in thresholds and exits, so they share
    one feature frame.
    """
    grid = list(grid) if grid is not None else default_grid()
    if DEFAULT_CANDIDATE not in grid:
        grid.append(DEFAULT_CANDIDATE)
    periods = {(c.params.donchian_period, c.params.macro_ema_period) for c in grid}
    if len(periods) != 1:
        raise ValueError("All candidates must share donchian_period and macro_ema_period")

    has_taker = (
        "taker_buy_volume" in candles.columns and candles["taker_buy_volume"].null_count() == 0
    )
    features = compute_preset_features(candles.sort("timestamp"), grid[0].params)
    engine = BacktestEngine(initial_capital=initial_capital)
    report = WalkForwardReport()

    for fold in folds:
        train = _window(features, fold.train_start, fold.train_end)
        test = _window(features, fold.test_start, fold.test_end)
        if train.height == 0 or test.height == 0:
            raise ValueError(f"No candles for fold {fold}")

        scored = [(c, _run(engine, train, c, has_taker)) for c in grid]
        chosen, train_m = max(scored, key=lambda cm: _score(cm[1], min_trades))
        report.folds.append(
            FoldResult(
                fold=fold,
                chosen=chosen,
                train=train_m,
                test=_run(engine, test, chosen, has_taker),
                baseline_test=_run(engine, test, DEFAULT_CANDIDATE, has_taker),
                candidates_tried=len(grid),
            )
        )
    return report
