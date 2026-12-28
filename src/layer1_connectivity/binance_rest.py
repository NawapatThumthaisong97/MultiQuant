"""
Binance USD-M Futures public REST data: closed 5m candles and funding history.
Shared by the backtest, the paper runner and the live/backtest comparison.
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import polars as pl

from src.core.models import BarData

FUTURES_REST = "https://fapi.binance.com"
# The older /ws path accepts kline subscriptions but never sends any data.
FUTURES_WS = "wss://fstream.binance.com/market/ws"
BAR_MS = 5 * 60 * 1000
PAGE = 1000


def _get(path: str, **params: Any) -> Any:
    # Always the fixed https FUTURES_REST host, so B310 (file:// or custom schemes) cannot apply.
    url = f"{FUTURES_REST}{path}?{urllib.parse.urlencode(params)}"
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=10) as res:  # nosec B310
                return json.load(res)
        except (OSError, ValueError):
            if attempt == 3:
                raise
            time.sleep(2**attempt)


def server_time_ms() -> int:
    return int(_get("/fapi/v1/time")["serverTime"])


def fetch_klines(symbol: str, start_ms: int, end_ms: int) -> list[BarData]:
    """Candles opening in [start_ms, end_ms). The caller keeps end_ms at or before the open one."""

    def page(start: int) -> Any:
        end = min(start + PAGE * BAR_MS, end_ms) - 1
        return _get(
            "/fapi/v1/klines",
            symbol=symbol,
            interval="5m",
            limit=PAGE,
            startTime=start,
            endTime=end,
        )

    with ThreadPoolExecutor(4) as pool:
        pages = list(pool.map(page, range(start_ms, end_ms, PAGE * BAR_MS)))
    return [
        BarData(
            symbol=symbol,
            timestamp=datetime.fromtimestamp(k[0] / 1000, UTC),
            open=float(k[1]),
            high=float(k[2]),
            low=float(k[3]),
            close=float(k[4]),
            volume=float(k[5]),
            timeframe="5m",
            taker_buy_volume=float(k[9]),
        )
        for rows in pages
        for k in rows
    ]


def fetch_funding(symbol: str, start_ms: int, end_ms: int) -> list[tuple[int, float, float | None]]:
    """(time_ms, rate, mark price) with start_ms < time <= end_ms; time is rounded to the minute."""
    out: dict[int, tuple[float, float | None]] = {}
    cursor = start_ms
    while True:
        rows = _get(
            "/fapi/v1/fundingRate",
            symbol=symbol,
            startTime=cursor,
            endTime=end_ms + 60_000,
            limit=PAGE,
        )
        for r in rows:
            t = round(r["fundingTime"] / 60_000) * 60_000
            if start_ms < t <= end_ms:
                mark = float(r["markPrice"]) if r.get("markPrice") else None
                out[t] = (float(r["fundingRate"]), mark)
        if len(rows) < PAGE:
            return [(t, *v) for t, v in sorted(out.items())]
        cursor = rows[-1]["fundingTime"] + 1


def futures_frame(symbol: str, start_ms: int, end_ms: int) -> pl.DataFrame:
    """Backtest input: candles plus `funding_per_unit`, what a long of 1 unit pays at that candle."""
    bars = fetch_klines(symbol, start_ms, end_ms)
    if not bars:
        raise ValueError(f"No {symbol} futures candles in the requested range")
    funding = {t: (rate, mark) for t, rate, mark in fetch_funding(symbol, start_ms, end_ms)}
    rows = []
    for b in bars:
        t = int(b.timestamp.timestamp() * 1000)
        rate, mark = funding.get(t, (0.0, None))
        rows.append(
            {
                "timestamp_ms": t,
                "timestamp": b.timestamp.replace(tzinfo=None),
                **b.model_dump(include={"open", "high", "low", "close", "volume"}),
                "taker_buy_volume": b.taker_buy_volume,
                "funding_per_unit": rate * (mark or b.open),
            }
        )
    return pl.DataFrame(rows, infer_schema_length=None)
