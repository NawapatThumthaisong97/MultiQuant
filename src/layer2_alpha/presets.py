"""
Single source of truth for the 5-minute strategy presets (P1 to P6).

The backtest (`BacktestEngine.prepare_5m_preset_signals`) and the live strategy
(`MTFVolatilitySqueezeAlpha`) both call `compute_preset_signals`, so a change to a
rule changes both at once. Every feature only looks back, so the value on a bar
computed from the full history equals the value computed from history up to that bar.
"""

from __future__ import annotations

from dataclasses import dataclass

import polars as pl

from src.layer2_alpha.indicators import (
    compute_adx,
    compute_atr,
    compute_bollinger_bands,
    compute_donchian_channels,
    compute_ema,
    compute_microstructure_flow,
    compute_rsi,
)

PRESET_COLUMNS = (
    "P1_RETAIL_EMA_5M",
    "P2_MINIMALIST_3PILLAR",
    "P3_VOLATILITY_SQUEEZE",
    "P4_SQUEEZE_ADX_REGIME",
    "P5_INSTITUTIONAL_ELITE",
    "P6_MTF_SQUEEZE_CHAMPION",
)
P6_COLUMN = "P6_MTF_SQUEEZE_CHAMPION"


@dataclass(frozen=True)
class PresetParams:
    """Tunable thresholds shared by every preset. Defaults are the published P6 values."""

    donchian_period: int = 96  # 8-hour structural range on 5m bars
    macro_ema_period: int = 576  # 48-hour macro trend
    rvol_threshold: float = 2.0
    taker_ratio_threshold: float = 0.58
    atr_spike_mult: float = 2.2  # skip bars whose ATR is above this multiple of its 8h mean
    squeeze_ratio: float = 0.85  # Bollinger bandwidth must be below this share of its 8h mean
    adx_threshold: float = 20.0

    @property
    def macro_col(self) -> str:
        return f"ema_{self.macro_ema_period}"

    @property
    def donchian_high_col(self) -> str:
        return f"donchian_high_{self.donchian_period}"

    @property
    def donchian_low_col(self) -> str:
        return f"donchian_low_{self.donchian_period}"


DEFAULT_PARAMS = PresetParams()


def compute_preset_features(
    df: pl.DataFrame, params: PresetParams = DEFAULT_PARAMS
) -> pl.DataFrame:
    """Indicator columns every preset reads. Needs open/high/low/close/volume."""
    res = compute_atr(df, 14)
    res = compute_ema(res, 9)
    res = compute_ema(res, 12, out_col="ema_1h")
    res = compute_ema(res, 21)
    res = compute_ema(res, 50)
    res = compute_ema(res, 144, out_col="ema_12h")
    res = compute_ema(res, 200)
    res = compute_ema(res, params.macro_ema_period)
    res = compute_bollinger_bands(res, 20, 2.0)
    res = compute_rsi(res, 14)
    res = compute_adx(res, 14)
    res = compute_donchian_channels(res, params.donchian_period)
    res = compute_microstructure_flow(res, 24)
    return res.with_columns(
        [
            pl.col("atr_14").rolling_mean(window_size=96, min_samples=1).alias("atr_base"),
            pl.col("bb_bandwidth").rolling_mean(window_size=96, min_samples=1).alias("bb_bw_mean"),
            pl.col("bb_bandwidth").rolling_min(window_size=12, min_samples=1).alias("bb_bw_min12"),
            pl.col("volume_delta").rolling_sum(window_size=12, min_samples=1).alias("cvd_1h"),
        ]
    )


def preset_conditions(
    params: PresetParams = DEFAULT_PARAMS, has_taker_flow: bool = True
) -> dict[str, tuple[pl.Expr, pl.Expr]]:
    """(long, short) boolean expressions per preset, over `compute_preset_features` output.

    Without taker-buy volume the order-flow filter cannot be checked, so P2 to P6 stay flat.
    """
    vol_ok = pl.col("atr_14") <= (pl.col("atr_base") * params.atr_spike_mult)
    squeeze_ok = pl.col("bb_bw_min12") < (pl.col("bb_bw_mean") * params.squeeze_ratio)
    flow_known = pl.lit(has_taker_flow)

    p1_l = (pl.col("ema_9") > pl.col("ema_21")) & (
        pl.col("ema_9").shift(1) <= pl.col("ema_21").shift(1)
    )
    p1_s = (pl.col("ema_9") < pl.col("ema_21")) & (
        pl.col("ema_9").shift(1) >= pl.col("ema_21").shift(1)
    )

    p2_l = (
        flow_known
        & (pl.col("close") > pl.col(params.donchian_high_col))
        & (pl.col("close") > pl.col(params.macro_col))
        & (pl.col("rvol") >= params.rvol_threshold)
        & (pl.col("taker_buy_ratio") >= params.taker_ratio_threshold)
        & vol_ok
    )
    p2_s = (
        flow_known
        & (pl.col("close") < pl.col(params.donchian_low_col))
        & (pl.col("close") < pl.col(params.macro_col))
        & (pl.col("rvol") >= params.rvol_threshold)
        & (pl.col("taker_buy_ratio") <= 1.0 - params.taker_ratio_threshold)
        & vol_ok
    )

    p3_l = squeeze_ok & p2_l & (pl.col("close") > pl.col("bb_upper"))
    p3_s = squeeze_ok & p2_s & (pl.col("close") < pl.col("bb_lower"))

    p4_l = p3_l & (pl.col("adx_14") >= params.adx_threshold)
    p4_s = p3_s & (pl.col("adx_14") >= params.adx_threshold)

    p5_l = p4_l & (pl.col("cvd_1h") > 0) & (pl.col("plus_di_14") > pl.col("minus_di_14"))
    p5_s = p4_s & (pl.col("cvd_1h") < 0) & (pl.col("minus_di_14") > pl.col("plus_di_14"))

    p6_l = p3_l & (pl.col("ema_1h") > pl.col("ema_12h"))
    p6_s = p3_s & (pl.col("ema_1h") < pl.col("ema_12h"))

    return {
        "P1_RETAIL_EMA_5M": (p1_l, p1_s),
        "P2_MINIMALIST_3PILLAR": (p2_l, p2_s),
        "P3_VOLATILITY_SQUEEZE": (p3_l, p3_s),
        "P4_SQUEEZE_ADX_REGIME": (p4_l, p4_s),
        "P5_INSTITUTIONAL_ELITE": (p5_l, p5_s),
        "P6_MTF_SQUEEZE_CHAMPION": (p6_l, p6_s),
    }


def compute_preset_signals(df: pl.DataFrame, params: PresetParams = DEFAULT_PARAMS) -> pl.DataFrame:
    """Features plus one column per preset: 1 long, -1 short, 0 flat."""
    res = compute_preset_features(df, params)
    has_taker = "taker_buy_volume" in df.columns and df["taker_buy_volume"].null_count() == 0
    conditions = preset_conditions(params, has_taker_flow=has_taker)
    return res.with_columns(
        [
            pl.when(long_c.fill_null(False))
            .then(1)
            .when(short_c.fill_null(False))
            .then(-1)
            .otherwise(0)
            .alias(name)
            for name, (long_c, short_c) in conditions.items()
        ]
    )
