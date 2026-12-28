"""The backtest and the live P6 strategy must give the same signal on every bar."""

import polars as pl
import pytest

from src.core.models import SignalDirection
from src.layer2_alpha.backtest import BacktestEngine
from src.layer2_alpha.presets import P6_COLUMN, PRESET_COLUMNS, compute_preset_signals
from src.layer2_alpha.strategies import MTFVolatilitySqueezeAlpha
from tests.test_live_pipeline import breakout_rows

WARMUP = 100


def mirrored(rows: list[dict]) -> list[dict]:
    """Same path flipped around the first close: breakouts become breakdowns."""
    base = rows[0]["close"]
    out = []
    for r in rows:
        flip = {k: 2 * base - r[k] for k in ("open", "close")}
        out.append(
            {
                **r,
                **flip,
                "high": 2 * base - r["low"],
                "low": 2 * base - r["high"],
                "taker_buy_volume": r["volume"] - r["taker_buy_volume"],
            }
        )
    return out


def live_signals(df: pl.DataFrame) -> list[int]:
    strat = MTFVolatilitySqueezeAlpha(warmup_period=WARMUP)
    out = []
    for i in range(len(df)):
        sig = strat.generate_signal("BTCUSDT", df.head(i + 1))
        out.append(0 if sig is None else (1 if sig.direction == SignalDirection.LONG else -1))
    return out


@pytest.mark.parametrize("make_rows", [breakout_rows, lambda: mirrored(breakout_rows())])
def test_live_strategy_matches_backtest_on_every_bar(make_rows):
    df = pl.DataFrame(make_rows())
    backtest = BacktestEngine().prepare_5m_preset_signals(df)[P6_COLUMN].to_list()
    live = live_signals(df)

    assert any(s != 0 for s in backtest[WARMUP:])  # the scenario really trades
    assert live[: WARMUP - 1] == [0] * (WARMUP - 1)
    assert live[WARMUP - 1 :] == backtest[WARMUP - 1 :]


def test_both_directions_are_covered():
    long_sig = compute_preset_signals(pl.DataFrame(breakout_rows()))[P6_COLUMN]
    short_sig = compute_preset_signals(pl.DataFrame(mirrored(breakout_rows())))[P6_COLUMN]
    assert (long_sig == 1).any() and not (long_sig == -1).any()
    assert (short_sig == -1).any() and not (short_sig == 1).any()


def test_without_taker_volume_flow_presets_stay_flat():
    df = pl.DataFrame(breakout_rows()).drop("taker_buy_volume")
    prepared = compute_preset_signals(df)
    for col in PRESET_COLUMNS[1:]:
        assert (prepared[col] == 0).all(), col
    assert live_signals(df) == [0] * len(df)
