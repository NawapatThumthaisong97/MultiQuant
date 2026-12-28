"""Paper runner must survive restarts, missed candles and dead feeds without losing a trade."""

import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import polars as pl
import pytest

import scripts.run_paper_trading as runner
from scripts.compare_paper import compare
from scripts.run_paper_trading import PaperTradingApp
from src.core.models import SignalDirection
from src.layer1_connectivity.websocket_client import BinanceWebSocketFeed
from src.layer2_alpha.backtest import BacktestEngine
from tests.test_live_pipeline import T0, isolate, kline

BAR_MS = 300_000
T0_MS = int(T0.timestamp() * 1000)


def candle(i, close, high=None, low=None, open_=None, closed=True):
    return kline(i, close, closed).model_copy(
        update={"open": open_ or close, "high": high or close, "low": low or close}
    )


def make_app(path) -> PaperTradingApp:
    return isolate(PaperTradingApp(symbols=["BTCUSDT"], initial_capital=10_000.0, run_dir=path))


async def app_with_position(path, direction=SignalDirection.LONG) -> PaperTradingApp:
    """Position opened at the close of candle 0: fill about 100, stop 1.5%, target 4.5%."""
    app = make_app(path)
    await app._on_kline_bar(candle(0, 100.0))
    await app._try_enter("BTCUSDT", direction, 100.0, 1.5, T0_MS)
    assert app.oms.get_positions()["BTCUSDT"].is_open
    return app


def events(path, kind):
    lines = (path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    return [e for e in map(json.loads, lines) if e["event"] == kind]


async def test_restart_restores_position_and_accounting(tmp_path):
    app = await app_with_position(tmp_path)
    app.win_count, app.halted = 3, True
    app._save_state()

    again = make_app(tmp_path)
    again._load_state()

    assert again.oms.get_positions() == app.oms.get_positions()
    assert again.oms.tracker.total_realized_pnl == app.oms.tracker.total_realized_pnl != 0
    assert again.targets == app.targets
    assert again.funding_due == app.funding_due
    assert again.last_closed_ms == {"BTCUSDT": T0_MS}
    assert (again.win_count, again.halted) == (3, True)


async def test_restart_refuses_a_different_capital(tmp_path):
    await app_with_position(tmp_path)
    other = PaperTradingApp(symbols=["BTCUSDT"], initial_capital=50.0, run_dir=tmp_path)
    with pytest.raises(SystemExit):
        other._load_state()


async def test_stop_hit_while_offline_is_applied_on_restart(tmp_path, monkeypatch):
    await app_with_position(tmp_path)
    app = make_app(tmp_path)
    app._load_state()
    # Candle 2 dips through the stop, then price recovers before we are back.
    history = [candle(0, 100.0), candle(1, 100.0), candle(2, 100.0, low=97.0), candle(3, 101.0)]
    monkeypatch.setattr(runner, "server_time_ms", lambda: T0_MS + 4 * BAR_MS + 1000)
    monkeypatch.setattr(runner, "fetch_klines", lambda s, a, b: history)
    monkeypatch.setattr(runner, "fetch_funding", lambda s, a, b: [])

    await app._preload("BTCUSDT")

    assert not app.oms.get_positions()["BTCUSDT"].is_open
    exit_fill = events(tmp_path, "fill")[-1]
    assert exit_fill["reason"] == "SL"
    assert exit_fill["bar_ms"] == T0_MS + 2 * BAR_MS
    assert exit_fill["price"] == pytest.approx(98.5, abs=0.1)
    assert app.last_exit_ms["BTCUSDT"] == T0_MS + 2 * BAR_MS


async def test_missed_candles_are_backfilled_after_reconnect(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    asked = []

    def fetch(symbol, start, end):
        asked.append((start, end))
        return [candle(1, 101.0), candle(2, 102.0)]

    monkeypatch.setattr(runner, "fetch_klines", fetch)
    await app._on_kline_bar(candle(0, 100.0))
    await app._on_kline_bar(candle(1, 100.5, closed=False))  # its closing message is lost
    await app._on_kline_bar(candle(3, 103.0, closed=False))

    assert asked == [(T0_MS + BAR_MS, T0_MS + 3 * BAR_MS)]
    assert [b.close for b in app.buffers["BTCUSDT"].get_bars("BTCUSDT")] == [100, 101, 102, 103]
    assert [e["recovered"] for e in events(tmp_path, "candle")] == [False, True, True]


async def test_failed_backfill_is_retried_and_position_stays_guarded(tmp_path, monkeypatch):
    app = await app_with_position(tmp_path)
    monkeypatch.setattr(runner, "RETRY_SEC", 0)

    def down(*_):
        raise OSError("offline")

    monkeypatch.setattr(runner, "fetch_klines", down)
    with pytest.raises(OSError):
        await app._on_kline_bar(candle(2, 97.0, closed=False))
    assert not app.oms.get_positions()["BTCUSDT"].is_open
    assert app.buffers["BTCUSDT"].count("BTCUSDT") == 1  # gap still open, next update retries


@pytest.mark.parametrize(
    ("direction", "bar", "reason", "price"),
    [
        (SignalDirection.LONG, {"close": 100.0, "low": 98.0, "high": 106.0}, "SL", 98.5),
        (SignalDirection.LONG, {"close": 104.0, "high": 105.0}, "TP", 104.5),
        (SignalDirection.SHORT, {"close": 100.0, "high": 102.0}, "SL", 101.5),
        (SignalDirection.LONG, {"close": 95.0}, "SL", 95.0),  # gap through the stop
    ],
)
async def test_wicks_trigger_exits_stop_first(tmp_path, direction, bar, reason, price):
    app = await app_with_position(tmp_path, direction)
    await app._on_kline_bar(candle(1, closed=False, **bar))
    fill = events(tmp_path, "fill")[-1]
    assert fill["reason"] == reason
    assert fill["price"] == pytest.approx(price, abs=0.1)


async def test_funding_is_charged_once_for_the_holding_period(tmp_path, monkeypatch):
    app = await app_with_position(tmp_path)
    qty = app.oms.get_positions()["BTCUSDT"].quantity
    before = app.oms.tracker.total_realized_pnl
    # Funding at the entry instant is not ours; the one at candle 12 is.
    rates = [(T0_MS + BAR_MS, 0.01, 100.0), (T0_MS + 12 * BAR_MS, 0.001, 100.0)]
    monkeypatch.setattr(
        runner, "fetch_funding", lambda s, a, b: [r for r in rates if a < r[0] <= b]
    )
    await app._settle_funding(T0_MS + 12 * BAR_MS)
    await app._settle_funding(T0_MS + 13 * BAR_MS)
    assert app.oms.tracker.total_realized_pnl == pytest.approx(before - qty * 100.0 * 0.001)


async def test_drawdown_limit_halts_for_good(tmp_path):
    app = make_app(tmp_path)
    app.oms.tracker.total_realized_pnl = -1_001.0
    await app._on_kline_bar(candle(0, 100.0))
    app.oms.tracker.total_realized_pnl = 0.0
    await app._on_kline_bar(candle(1, 100.0))
    await app._try_enter("BTCUSDT", SignalDirection.LONG, 100.0, 1.5, T0_MS + BAR_MS)
    assert app.halted
    assert (
        "BTCUSDT" not in app.oms.get_positions() or not app.oms.get_positions()["BTCUSDT"].is_open
    )
    assert events(tmp_path, "rejected")


async def test_silent_feed_is_reconnected(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    app.feed = AsyncMock()
    app.last_update = -1e9
    await app._check_feed()
    app.feed.disconnect.assert_awaited_once()
    app.feed.connect.assert_awaited_once()
    assert events(tmp_path, "feed_stale")


async def test_second_process_on_same_account_is_refused(tmp_path):
    first, second = make_app(tmp_path), make_app(tmp_path)
    first._acquire_lock()
    with pytest.raises(SystemExit):
        second._acquire_lock()


async def test_feed_backoff_survives_a_very_long_outage(monkeypatch):
    feed = BinanceWebSocketFeed(["BTCUSDT"], max_reconnect_retries=5000)
    feed._reconnect_count = 3000
    naps = []

    async def nap(sec):
        naps.append(sec)
        feed._running = False

    monkeypatch.setattr("src.layer1_connectivity.websocket_client.asyncio.sleep", nap)
    monkeypatch.setattr(
        "src.layer1_connectivity.websocket_client.websockets.connect",
        lambda *a, **k: (_ for _ in ()).throw(OSError("offline")),
    )
    feed._running = True
    await feed._connection_loop()
    assert naps and naps[0] <= 30.0


def test_feed_url_uses_the_configured_host_for_many_symbols():
    feed = BinanceWebSocketFeed(
        ["BTCUSDT", "XAUUSDT"], base_ws_url="wss://x.test/market/ws", stream_type="kline_5m"
    )
    url = "wss://x.test/market/stream?streams=btcusdt@kline_5m/xauusdt@kline_5m"
    assert feed._build_stream_url() == url


def test_backtest_charges_funding_and_exposes_trades():
    n = 30
    df = pl.DataFrame(
        {
            "timestamp": [T0.replace(tzinfo=None) + timedelta(minutes=5 * i) for i in range(n)],
            "high": [100.0] * n,
            "low": [100.0] * 20 + [90.0] * 10,
            "close": [100.0] * n,
            "atr_14": [0.1] * n,
            "sig": [0, 1] + [0] * (n - 2),
            # candle 2 opens at the entry instant (not charged); candle 12 is charged
            "funding_per_unit": [0.0, 0.0, 5.0] + [0.0] * 9 + [0.1] + [0.0] * 17,
        }
    )
    engine = BacktestEngine(initial_capital=10_000.0, taker_fee_pct=0.0, slippage_bps=0.0)
    m = engine.run_5m_preset(df, "sig", "x")
    (trade,) = m.trades
    assert (trade["side"], trade["entry_price"], trade["reason"]) == ("LONG", 100.0, "SL")
    assert trade["entry_time"] == df["timestamp"][1]
    assert trade["pnl"] == pytest.approx(45.0 * -1.5 - 45.0 * 0.1)
    assert m.final_equity == pytest.approx(10_000.0 + trade["pnl"], abs=0.01)


async def test_compare_reports_clean_run_and_flags_a_missing_candle(tmp_path):
    app = await app_with_position(tmp_path)
    for i in range(1, 6):
        await app._on_kline_bar(candle(i, 100.0 + i / 10))
    await asyncio.sleep(0)
    log = [json.loads(x) for x in (tmp_path / "events.jsonl").read_text("utf-8").splitlines()]
    rows = [e for e in log if e["event"] == "candle"]
    truth = pl.DataFrame({"timestamp_ms": [r["bar_ms"] for r in rows], "signal": [0] * 6})

    clean = compare(log, truth, backtest_trades=[], initial_capital=10_000.0)
    assert clean["candle_coverage_pct"] == 100.0
    assert abs(clean["equity_gap"]) < 0.01
    assert clean["signal_mismatches"] == []
    assert len(clean["entries_only_live"]) == 1

    holed = compare([e for e in log if e is not rows[3]], truth, [], 10_000.0)
    assert holed["candle_coverage_pct"] == pytest.approx(500 / 6)


def test_backtest_exposes_the_trade_still_open_at_the_end():
    df = pl.DataFrame(
        {
            "timestamp": [T0.replace(tzinfo=None) + timedelta(minutes=5 * i) for i in range(5)],
            **{c: [100.0] * 5 for c in ("high", "low", "close")},
            "atr_14": [0.1] * 5,
            "sig": [0, 0, -1, 0, 0],
        }
    )
    m = BacktestEngine(initial_capital=10_000.0).run_5m_preset(df, "sig", "x")
    assert m.trades == []
    assert m.open_trade is not None
    assert (m.open_trade["side"], m.open_trade["entry_time"]) == ("SHORT", df["timestamp"][2])
