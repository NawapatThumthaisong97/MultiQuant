"""Live runners must see the same bars, signals and exits as the backtest."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import numpy as np
import polars as pl
import pytest

from main import MultiQuantEngine
from scripts.run_paper_trading import PaperTradingApp
from src.core.models import AlphaSignal, BarData, SignalDirection, TickData
from src.layer1_connectivity.feed_handler import MarketDataParser
from src.layer2_alpha.backtest import BacktestEngine
from src.layer2_alpha.buffer import RollingBarBuffer

T0 = datetime(2026, 1, 1, tzinfo=UTC)


class FakeState:
    """In-memory state so tests never touch the real SQLite file or Redis."""

    def __init__(self) -> None:
        self.ticks: dict[str, TickData] = {}
        self.record_fill = AsyncMock()
        self.record_order = AsyncMock()
        self.record_portfolio_snapshot = AsyncMock()

    async def cache_market_tick(self, tick: TickData) -> None:
        self.ticks[tick.symbol] = tick

    async def get_latest_tick(self, symbol: str) -> TickData | None:
        return self.ticks.get(symbol)


def isolate(app):
    app.state_mgr = FakeState()
    app.notifier = AsyncMock()
    return app


def kline(i: int, close: float, closed: bool, volume: float = 1.0) -> BarData:
    bar = MarketDataParser.parse_binance_kline(
        {
            "s": "BTCUSDT",
            "k": {
                "t": int((T0 + timedelta(minutes=5 * i)).timestamp() * 1000),
                "i": "5m",
                "o": str(close),
                "h": str(close),
                "l": str(close),
                "c": str(close),
                "v": str(volume),
                "V": str(volume * 0.6),
                "x": closed,
            },
        }
    )
    assert bar is not None
    return bar


def breakout_rows() -> list[dict]:
    """Quiet range, then high-volume breakouts: gives the P6 preset real signals."""
    rng = np.random.default_rng(7)
    price, rows = 60_000.0, []
    for i in range(420):
        breakout = i > 150 and i % 60 < 4
        prev = price
        price *= 1 + (0.003 if breakout else rng.normal(0, 0.0002))
        volume = 500.0 if breakout else 100.0
        rows.append(
            {
                "timestamp": T0 + timedelta(minutes=5 * i),
                "open": prev,
                "high": max(prev, price) + 5,
                "low": min(prev, price) - 5,
                "close": price,
                "volume": volume,
                "taker_buy_volume": volume * (0.7 if breakout else 0.5),
            }
        )
    return rows


def test_buffer_keeps_one_row_per_candle_with_taker_volume():
    buf = RollingBarBuffer(maxlen=10)
    buf.add_bar(kline(0, 100.0, closed=False, volume=1.0))
    buf.add_bar(kline(0, 101.0, closed=True, volume=5.0))
    buf.add_bar(kline(1, 102.0, closed=False, volume=2.0))

    df = buf.to_polars("BTCUSDT")
    assert df is not None
    assert df["close"].to_list() == [101.0, 102.0]
    assert df["taker_buy_volume"].to_list() == pytest.approx([3.0, 1.2])


async def test_paper_first_entry_matches_backtest(tmp_path):
    rows = breakout_rows()
    df = pl.DataFrame(rows)
    sig = BacktestEngine().prepare_5m_preset_signals(df)["P6_MTF_SQUEEZE_CHAMPION"].to_list()
    expected = next(i for i, s in enumerate(sig) if s != 0)
    assert expected >= 100  # after live warmup

    app = isolate(PaperTradingApp(initial_capital=10_000.0, run_dir=tmp_path))
    app.alpha_strategy.warmup_period = 100
    orders = []

    async def capture(order, current_price):
        orders.append((order, current_price))

    app.oms.submit_order = capture
    for row in rows:
        bar = BarData(symbol="BTCUSDT", timeframe="5m", **row)
        # A forming candle that already looks like a finished breakout must not trade.
        await app._on_kline_bar(bar.model_copy(update={"is_closed": False}))
        assert not orders
        await app._on_kline_bar(bar)
        if orders:
            break

    order, price = orders[0]
    assert app.buffers["BTCUSDT"].count("BTCUSDT") - 1 == expected
    # Same stop floor (1.5%) and allocation cap (45%) as BacktestEngine.run_5m_preset
    assert abs(price - order.stop_price) / price == pytest.approx(0.015, rel=1e-3)
    assert order.quantity * price == pytest.approx(4_500.0, rel=1e-3)


def test_paper_cooldown_matches_backtest():
    assert PaperTradingApp().trade_cooldown_sec == 72 * 5 * 60


async def test_paper_small_winner_is_counted_as_win(tmp_path):
    app = isolate(PaperTradingApp(initial_capital=50.0, run_dir=tmp_path))
    await app._on_kline_bar(kline(0, 80_000.0, closed=True))
    await app._try_enter("BTCUSDT", SignalDirection.LONG, 80_000.0, 1_200.0, 0)
    await app._on_kline_bar(kline(1, 90_000.0, closed=False))

    assert not app.oms.get_positions()["BTCUSDT"].is_open
    assert (app.win_count, app.loss_count) == (1, 0)


async def open_main_position(direction: SignalDirection) -> MultiQuantEngine:
    engine = isolate(MultiQuantEngine())
    await engine._handle_market_bar(kline(0, 100.0, closed=False))
    signal = AlphaSignal(symbol="BTCUSDT", direction=direction, metadata={"atr": 1.0})
    await engine._handle_alpha_signal(signal)
    # A second signal while in a position must not stack or flip it.
    await engine._handle_alpha_signal(signal)
    assert engine.oms.get_positions()["BTCUSDT"].side == direction
    assert len(engine.oms.get_open_orders()) == 2
    return engine


@pytest.mark.parametrize(
    ("direction", "exit_price", "wins"),
    [
        (SignalDirection.LONG, 97.9, 0),
        (SignalDirection.LONG, 103.1, 1),
        (SignalDirection.SHORT, 102.1, 0),
        (SignalDirection.SHORT, 96.9, 1),
    ],
)
async def test_main_exits_at_stop_or_target(direction, exit_price, wins):
    engine = await open_main_position(direction)
    await engine._handle_market_bar(kline(0, 100.5, closed=False))
    assert engine.oms.get_positions()["BTCUSDT"].is_open

    await engine._handle_market_bar(kline(0, exit_price, closed=False))

    assert not engine.oms.get_positions()["BTCUSDT"].is_open
    assert engine.oms.get_open_orders() == []
    assert engine.state_mgr.record_fill.await_count == 2  # one entry, one exit
    assert (engine.win_count, engine.loss_count) == (wins, 1 - wins)
    engine.notifier.notify_trade_close.assert_awaited_once()


async def test_main_feeds_alpha_only_closed_candles():
    engine = isolate(MultiQuantEngine())
    assert engine.feed.stream_type == "kline_5m"
    for closed in (False, False, True):
        await engine._handle_market_bar(kline(0, 100.0, closed=closed))
    await engine._handle_market_bar(kline(1, 100.0, closed=False))
    assert engine.alpha_engine.buffer.count("BTCUSDT") == 1
