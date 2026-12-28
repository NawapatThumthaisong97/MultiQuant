"""
Look-ahead-free building blocks for the research scripts.

Every function returns, for bar t, only what is known at the close of bar t.
The old scripts found swing highs with `rolling(2w + 1, center=True)`, which
uses the next w bars; here a swing at bar t - w is only confirmed at bar t.
Plain NumPy, so the tests need nothing beyond the core dependencies.
"""

from __future__ import annotations

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from numpy.typing import ArrayLike, NDArray


def _confirmed_extreme(values: ArrayLike, window: int, use_max: bool) -> NDArray[np.bool_]:
    """True at bar t when bar t - window is the extreme of bars t - 2*window .. t."""
    arr = np.asarray(values, dtype=float)
    out = np.zeros(len(arr), dtype=bool)
    k = 2 * window + 1
    if len(arr) < k:
        return out
    win = sliding_window_view(arr, k)
    extreme = win.max(axis=1) if use_max else win.min(axis=1)
    out[k - 1 :] = win[:, window] == extreme
    return out


def confirmed_swing_highs(high: ArrayLike, window: int = 5) -> NDArray[np.bool_]:
    return _confirmed_extreme(high, window, use_max=True)


def confirmed_swing_lows(low: ArrayLike, window: int = 5) -> NDArray[np.bool_]:
    return _confirmed_extreme(low, window, use_max=False)


def last_confirmed_level(
    values: ArrayLike, confirmed: NDArray[np.bool_], window: int
) -> NDArray[np.float64]:
    """Price of the latest confirmed swing as known at each bar (NaN before the first)."""
    arr = np.asarray(values, dtype=float)
    level = np.full(len(arr), np.nan)
    current = np.nan
    for t in range(len(arr)):
        if confirmed[t]:
            current = arr[t - window]
        level[t] = current
    return level


def market_structure(
    high: ArrayLike, low: ArrayLike, close: ArrayLike, window: int = 5
) -> dict[str, NDArray[np.float64] | NDArray[np.bool_]]:
    """Last resistance and support from confirmed swings, and break-of-structure flags."""
    hi = np.asarray(high, dtype=float)
    lo = np.asarray(low, dtype=float)
    cl = np.asarray(close, dtype=float)
    resistance = last_confirmed_level(hi, confirmed_swing_highs(hi, window), window)
    support = last_confirmed_level(lo, confirmed_swing_lows(lo, window), window)
    prev = np.concatenate(([np.nan], cl[:-1]))
    with np.errstate(invalid="ignore"):
        bos_up = (cl > resistance) & (prev <= resistance)
        bos_down = (cl < support) & (prev >= support)
    return {
        "last_resistance": resistance,
        "last_support": support,
        "bos_up": bos_up,
        "bos_down": bos_down,
    }


def fair_value_gaps(high: ArrayLike, low: ArrayLike) -> dict[str, NDArray[np.bool_]]:
    """Three-candle gaps; uses bars t - 2 .. t only."""
    hi = np.asarray(high, dtype=float)
    lo = np.asarray(low, dtype=float)
    bull = np.zeros(len(hi), dtype=bool)
    bear = np.zeros(len(hi), dtype=bool)
    bull[2:] = lo[2:] > hi[:-2]
    bear[2:] = hi[2:] < lo[:-2]
    return {"fvg_bullish": bull, "fvg_bearish": bear}


def purged_split(n_rows: int, train_frac: float, horizon: int) -> tuple[slice, slice]:
    """Chronological train/test split with a gap of `horizon` rows.

    A label at row t looks `horizon` rows ahead, so the last `horizon` training labels
    would otherwise be computed from test-period prices. Those rows are dropped.
    """
    if not 0.0 < train_frac < 1.0:
        raise ValueError("train_frac must be between 0 and 1")
    split = int(n_rows * train_frac)
    train_end = max(0, split - horizon)
    return slice(0, train_end), slice(split, n_rows)
