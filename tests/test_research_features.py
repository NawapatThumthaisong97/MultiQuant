"""Research features must only use data known at the close of each bar."""

import numpy as np
import pytest

from research.features import (
    confirmed_swing_highs,
    confirmed_swing_lows,
    fair_value_gaps,
    market_structure,
    purged_split,
)


def random_bars(n: int = 400, seed: int = 3) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    close = 100.0 * np.cumprod(1 + rng.normal(0, 0.01, n))
    high = close * (1 + np.abs(rng.normal(0, 0.004, n)))
    low = close * (1 - np.abs(rng.normal(0, 0.004, n)))
    return high, low, close


def test_features_do_not_change_when_the_future_changes():
    high, low, close = random_bars()
    full = market_structure(high, low, close, window=5)
    full_gaps = fair_value_gaps(high, low)
    rng = np.random.default_rng(99)
    for t in range(0, len(close), 7):
        # Replace everything after bar t with unrelated prices
        h2, l2, c2 = high.copy(), low.copy(), close.copy()
        tail = len(close) - t - 1
        c2[t + 1 :] = rng.uniform(50, 150, tail)
        h2[t + 1 :] = c2[t + 1 :] * 1.01
        l2[t + 1 :] = c2[t + 1 :] * 0.99
        changed = market_structure(h2, l2, c2, window=5)
        changed_gaps = fair_value_gaps(h2, l2)
        for key, values in full.items():
            np.testing.assert_array_equal(changed[key][: t + 1], values[: t + 1], err_msg=key)
        for key, values in full_gaps.items():
            np.testing.assert_array_equal(changed_gaps[key][: t + 1], values[: t + 1])


def test_swing_is_confirmed_window_bars_later():
    high = np.array([1, 2, 3, 9, 3, 2, 1, 1, 1], dtype=float)
    low = -high
    w = 3
    # The peak sits at bar 3 and needs bars 4..6 to be lower, so it is known at bar 6.
    assert np.flatnonzero(confirmed_swing_highs(high, w)).tolist() == [6]
    assert np.flatnonzero(confirmed_swing_lows(low, w)).tolist() == [6]
    levels = market_structure(high, low, high, window=w)["last_resistance"]
    assert np.isnan(levels[:6]).all()
    assert (levels[6:] == 9).all()


def test_purged_split_leaves_a_gap_of_the_label_horizon():
    train, test = purged_split(100, train_frac=0.8, horizon=3)
    assert (train.start, train.stop) == (0, 77)
    assert (test.start, test.stop) == (80, 100)
    with pytest.raises(ValueError):
        purged_split(100, train_frac=1.0, horizon=3)
