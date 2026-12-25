"""
Institutional-Grade Live Paper Trading Runner.
Connects real-time Binance 5-minute Candlestick (Kline) streams,
evaluates the P6 MTF squeeze on closed candles, enforces pre-trade risk gates,
and executes realistic simulated fills with dynamic TP/SL and trade cooldowns.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
import time
import uuid
from collections.abc import Coroutine
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

# Add project root to sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from config.settings import settings
from src.core.models import (
    AlphaSignal,
    BarData,
    FillEvent,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    PortfolioState,
    Position,
    SignalDirection,
    TickData,
)
from src.layer1_connectivity.binance_rest import (
    BAR_MS,
    FUTURES_WS,
    fetch_funding,
    fetch_klines,
    server_time_ms,
)
from src.layer1_connectivity.websocket_client import BinanceWebSocketFeed
from src.layer2_alpha.buffer import RollingBarBuffer
from src.layer2_alpha.indicators import compute_atr, compute_ema
from src.layer2_alpha.strategies import MTFVolatilitySqueezeAlpha
from src.layer3_risk.drawdown_guard import DrawdownGuard
from src.layer3_risk.position_sizer import VolatilityPositionSizer
from src.layer3_risk.risk_manager import PreTradeRiskManager
from src.layer4_oms.oms_engine import OMSEngine
from src.layer5_state.state_manager import StateManager
from src.layer6_monitoring.discord_notifier import DiscordNotifier
from src.layer6_monitoring.metrics import MetricsCollector

# Configure clean logging
logging.basicConfig(level=logging.WARNING, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("multiquant.paper_trading")

# Must match the P6 arguments and allocation cap of BacktestEngine.run_5m_preset
STOP_ATR_MULT = 4.5
MIN_STOP_PCT = 0.015
RISK_REWARD = 3.0
MAX_ALLOCATION_PCT = 0.45
COOLDOWN_SEC = 72 * 5 * 60.0
MAX_DRAWDOWN_PCT = 0.10
BUFFER_BARS = 1500
WARMUP_BARS = 1000  # EMA 576 gives false signals on a short history
STALE_SEC = 60.0
RETRY_SEC = 5.0
PERSISTED = (
    "targets",
    "last_exit_ms",
    "last_closed_ms",
    "funding_due",
    "funding_paid",
    "win_count",
    "loss_count",
    "halted",
)


def _ms(bar: BarData) -> int:
    return int(bar.timestamp.timestamp() * 1000)


class PaperTradingApp:
    """Professional live paper trading runner with visual dashboard and risk controls."""

    def __init__(
        self,
        symbols: list[str] | None = None,
        initial_capital: float | None = None,
        trade_cooldown_sec: float = COOLDOWN_SEC,
        demo_mode: bool = False,
        run_dir: Path | None = None,
        metrics_port: int | None = None,
        quiet: bool = False,
    ) -> None:
        self.symbols = [s.upper() for s in (symbols or ["BTCUSDT"])]
        self.trade_cooldown_sec = trade_cooldown_sec
        self.initial_capital = (
            initial_capital if initial_capital is not None else settings.INITIAL_CAPITAL
        )
        self.demo_mode = demo_mode
        self._demo_executed = False
        self.quiet = quiet

        # One folder per account. Demo trades never touch a real run.
        account = "-".join(self.symbols) + ("-demo" if demo_mode else "")
        self.run_dir = run_dir or PROJECT_ROOT / "data" / "paper" / account

        self.notifier = DiscordNotifier(webhook_url=settings.DISCORD_WEBHOOK_URL)
        self.metrics = MetricsCollector(port=metrics_port or settings.PROMETHEUS_METRICS_PORT)
        self.state_mgr = StateManager(
            db_path=str(self.run_dir / "state.db"),
            redis_host=settings.REDIS_HOST,
            redis_port=settings.REDIS_PORT,
        )
        self.oms = OMSEngine(on_fill=self._on_fill_event)
        self.risk_manager = PreTradeRiskManager(
            position_sizer=VolatilityPositionSizer(
                atr_multiplier=STOP_ATR_MULT,
                risk_reward_ratio=RISK_REWARD,
                max_allocation_pct=MAX_ALLOCATION_PCT,
            ),
            # The backtest has no half-size zone, so only the halt stays active.
            drawdown_guard=DrawdownGuard(
                warning_drawdown_pct=MAX_DRAWDOWN_PCT, max_drawdown_pct=MAX_DRAWDOWN_PCT
            ),
        )
        self.alpha_strategy = MTFVolatilitySqueezeAlpha(warmup_period=WARMUP_BARS)

        self.buffers: dict[str, RollingBarBuffer] = {
            s: RollingBarBuffer(maxlen=BUFFER_BARS) for s in self.symbols
        }

        self.portfolio = PortfolioState(
            total_equity=self.initial_capital,
            cash=self.initial_capital,
            initial_capital=self.initial_capital,
            peak_equity=self.initial_capital,
        )

        self.latest_prices: dict[str, float] = {}
        self.latest_atrs: dict[str, float] = {}
        self.last_crossover_state: dict[str, str] = {}  # "BULLISH", "BEARISH"
        self.planned: dict[str, dict[str, Any]] = {}
        self.closing: dict[str, dict[str, Any]] = {}
        self.last_fill_summary: str = "Awaiting trade setups..."
        self.feed: BinanceWebSocketFeed | None = None
        self.last_update = time.monotonic()
        self._alerts: set[asyncio.Task[Any]] = set()
        self._running = False

        # Saved to state.json and restored after a restart
        self.targets: dict[str, dict[str, Any]] = {}
        self.last_exit_ms: dict[str, int] = {}
        self.last_closed_ms: dict[str, int] = {}
        self.funding_due: list[dict[str, Any]] = []
        self.funding_paid: float = 0.0
        self.win_count: int = 0
        self.loss_count: int = 0
        self.halted: bool = False

    # ------------------------------------------------------------------
    # Durable state and event log
    # ------------------------------------------------------------------
    def _acquire_lock(self) -> None:
        """Hold an exclusive lock for the life of the process; the OS frees it after a crash."""
        self._lock = sqlite3.connect(self.run_dir / "lock.db", timeout=0, isolation_level=None)
        try:
            self._lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise SystemExit(f"Another process already trades the account in {self.run_dir}")

    def _log(self, event: str, **fields: Any) -> None:
        """Append one line to events.jsonl, the record compare_paper.py reads."""
        line = json.dumps(
            {"event": event, "logged_at": datetime.now(timezone.utc).isoformat(), **fields},
            default=str,
        )
        with open(self.run_dir / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def _save_state(self) -> None:
        state = {
            "initial_capital": self.initial_capital,
            "peak_equity": self.portfolio.peak_equity,
            "positions": {s: p.model_dump() for s, p in self.oms.get_positions().items()},
            "realized_pnl": self.oms.tracker.total_realized_pnl,
            "fees_paid": self.oms.tracker.total_fees_paid,
            **{key: getattr(self, key) for key in PERSISTED},
        }
        tmp = self.run_dir / "state.tmp"
        tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, self.run_dir / "state.json")
                return
            except PermissionError:  # Windows: a virus scanner or editor holds the file briefly
                if attempt == 4:
                    raise
                time.sleep(0.05)

    def _load_state(self) -> None:
        path = self.run_dir / "state.json"
        if not path.exists():
            return
        state = json.loads(path.read_text(encoding="utf-8"))
        if state["initial_capital"] != self.initial_capital:
            raise SystemExit(
                f"{path} was started with ${state['initial_capital']:,.2f}, "
                f"not ${self.initial_capital:,.2f}. Use the same --capital or a new --run-dir."
            )
        self.oms.tracker.restore(
            {s: Position(**p) for s, p in state["positions"].items()},
            realized_pnl=state["realized_pnl"],
            fees_paid=state["fees_paid"],
        )
        for key in PERSISTED:
            setattr(self, key, state[key])
        self.portfolio.peak_equity = state["peak_equity"]
        self._update_portfolio()

    def _update_portfolio(self) -> None:
        positions = self.oms.get_positions()
        p = self.portfolio
        p.positions = positions
        p.total_equity = (
            p.initial_capital
            + self.oms.tracker.total_realized_pnl
            + sum(x.unrealized_pnl for x in positions.values())
        )
        p.cash = max(0.0, p.total_equity - sum(x.notional_value for x in positions.values()))
        p.peak_equity = max(p.peak_equity, p.total_equity)
        p.timestamp = datetime.now(timezone.utc)

    def _alert(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Send a Discord alert without holding up the price feed."""
        task = asyncio.create_task(coro)
        self._alerts.add(task)
        task.add_done_callback(self._alerts.discard)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """Initialize all layers and start the paper trading loop."""
        self._running = True
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self._acquire_lock()
        handler = RotatingFileHandler(
            self.run_dir / "app.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        logging.getLogger().addHandler(handler)
        self._load_state()
        self.metrics.start_server()
        await self.state_mgr.initialize()

        print("\n" + "=" * 80)
        print("🚀 MULTIQUANT PAPER TRADING ENGINE STARTED")
        print(f"   Universe: {self.symbols} | Binance USD-M Futures 5m (P6 MTF Squeeze)")
        print(f"   Equity: ${self.portfolio.total_equity:,.2f} | Account folder: {self.run_dir}")
        print(f"   Trade Cooldown: {self.trade_cooldown_sec / 3600:.1f}h per asset")
        print(f"   🔔 Discord Alerts: {'ACTIVE' if settings.DISCORD_WEBHOOK_URL else 'INACTIVE'}")
        print(f"   📊 Prometheus Endpoint: http://localhost:{self.metrics.port}/metrics")
        print("=" * 80 + "\n", flush=True)

        self._log("start", symbols=self.symbols, equity=self.portfolio.total_equity)
        self.metrics.record_portfolio(self.portfolio, realized_pnl=0.0, unrealized_pnl=0.0)

        for sym in self.symbols:
            while True:  # Never trade without full history
                try:
                    await self._preload(sym)
                    break
                except Exception as e:
                    logger.error("Preload failed for %s, retrying: %s", sym, e)
                    self._log("error", where="preload", error=repr(e))
                    await asyncio.sleep(RETRY_SEC)

        self._alert(self.notifier.notify_startup(self.portfolio.total_equity, self.symbols))

        self.feed = BinanceWebSocketFeed(
            symbols=self.symbols,
            base_ws_url=FUTURES_WS,
            stream_type="kline_5m",
            on_bar=self._on_kline_bar,
            max_reconnect_retries=sys.maxsize,
        )
        self.last_update = time.monotonic()
        await self.feed.connect()

        dashboard_task = asyncio.create_task(self._dashboard_loop())
        try:
            while self._running:
                await asyncio.sleep(1.0)
                await self._check_feed()
        finally:
            dashboard_task.cancel()
            await self._shutdown()

    async def _check_feed(self) -> None:
        """Reconnect when the feed goes silent, including a socket that stays open but sends nothing."""
        silent = time.monotonic() - self.last_update
        if silent < STALE_SEC or self.feed is None:
            return
        logger.error("No candle update for %.0fs, reconnecting", silent)
        self._log("feed_stale", silent_sec=round(silent))
        self._alert(
            self.notifier.send_embed(
                title="⚠️ Price feed silent",
                description=f"{', '.join(self.symbols)}: no update for {silent:.0f}s. Reconnecting.",
            )
        )
        self.last_update = time.monotonic()
        try:
            await self.feed.disconnect()
        finally:
            await self.feed.connect()

    async def _shutdown(self) -> None:
        if self.feed:
            await self.feed.disconnect()
        self._save_state()
        self._log("stop", equity=self.portfolio.total_equity)
        await self.state_mgr.shutdown()

        self._alert(
            self.notifier.notify_shutdown(
                final_equity=self.portfolio.total_equity,
                realized_pnl=self.oms.tracker.total_realized_pnl,
                total_trades=self.win_count + self.loss_count,
                win_count=self.win_count,
                loss_count=self.loss_count,
            )
        )
        await asyncio.wait(self._alerts, timeout=12)
        await self.notifier.close()
        print("\n⏹️ Paper trading engine shut down cleanly.")

    # ------------------------------------------------------------------
    # Candles: live, missed and preloaded
    # ------------------------------------------------------------------
    async def _fetch_closed(self, sym: str, start_ms: int, end_ms: int) -> list[BarData]:
        """Closed candles in [start_ms, end_ms); waits briefly for the newest one to be published."""
        bars: list[BarData] = []
        for _ in range(3):
            bars = await asyncio.to_thread(fetch_klines, sym, start_ms, end_ms)
            if bars and _ms(bars[-1]) == end_ms - BAR_MS:
                return bars
            await asyncio.sleep(RETRY_SEC)
        self._log("gap", symbol=sym, start_ms=start_ms, end_ms=end_ms, received=len(bars))
        return bars

    async def _preload(self, sym: str) -> None:
        """Fill the buffer; candles closed since the last run also go through the exit checks."""
        now = await asyncio.to_thread(server_time_ms)
        end = now // BAR_MS * BAR_MS
        seen = self.last_closed_ms.get(sym)
        start = end - BUFFER_BARS * BAR_MS
        if seen is not None:
            start = min(start, seen + BAR_MS)
        self.buffers[sym].clear(sym)
        for bar in await self._fetch_closed(sym, start, end):
            if seen is not None and _ms(bar) > seen:
                await self._on_missed_bar(bar)
            else:
                self.buffers[sym].add_bar(bar)
        print(f"   ✅ Preloaded {self.buffers[sym].count(sym)} closed 5m bars for {sym}", flush=True)

    async def _on_missed_bar(self, bar: BarData) -> None:
        self.buffers[bar.symbol].add_bar(bar)
        await self._check_exit(bar, missed=True)
        await self._on_closed_bar(bar, missed=True)

    async def _on_kline_bar(self, bar: BarData) -> None:
        """
        Receives real-time 5-minute candlestick updates from Binance.
        Every update marks price and checks stop loss / take profit;
        only a closed candle may open a trade.
        """
        self.last_update = time.monotonic()
        try:
            await self._process_update(bar)
        except Exception as e:
            self._log("error", where="candle", bar_ms=_ms(bar), error=repr(e))
            raise

    async def _process_update(self, bar: BarData) -> None:
        sym = bar.symbol
        buf = self.buffers.get(sym)
        if not buf:
            return

        recent = buf.get_bars(sym)[-1:]
        if recent:
            last, last_ms = recent[0], _ms(recent[0])
            if _ms(bar) < last_ms or (_ms(bar) == last_ms and last.is_closed):
                return  # Late or repeated message
            resume = last_ms + BAR_MS if last.is_closed else last_ms
            if _ms(bar) > last_ms and resume < _ms(bar):
                try:
                    missed = await self._fetch_closed(sym, resume, _ms(bar))
                except Exception:
                    await self._check_exit(bar, missed=False)
                    await asyncio.sleep(RETRY_SEC)
                    raise  # Buffer is untouched, so the next update tries again
                for m in missed:
                    await self._on_missed_bar(m)

        self.latest_prices[sym] = bar.close
        self.oms.tracker.update_mark_price(sym, bar.close)
        tick = TickData(
            symbol=sym,
            bid_price=bar.close,
            ask_price=bar.close,
            last_price=bar.close,
            volume=bar.volume,
            timestamp=bar.timestamp,
        )
        self.metrics.record_tick(tick)
        self.metrics.record_market_price(sym, bar.close, self.latest_atrs.get(sym, 0.0))

        buf.add_bar(bar)
        await self._check_exit(bar, missed=False)
        if bar.is_closed:
            await self._on_closed_bar(bar, missed=False)

        if self.demo_mode and not self._demo_executed:
            self._demo_executed = True
            asyncio.create_task(self._run_demo_trade_flow(sym, bar.close, _ms(bar)))

    async def _on_closed_bar(self, bar: BarData, missed: bool) -> None:
        """Evaluate the strategy on a finished candle, log it, and enter if allowed."""
        sym, bar_ms = bar.symbol, _ms(bar)
        self.oms.tracker.update_mark_price(sym, bar.close)
        self._update_portfolio()
        if not self.halted and self.portfolio.drawdown_pct >= MAX_DRAWDOWN_PCT:
            self.halted = True  # Stays halted: the agreed end of the run
            self._log("halt", drawdown=self.portfolio.drawdown_pct)
            self._alert(
                self.notifier.notify_circuit_breaker(
                    "HALT_TRADING", self.portfolio.drawdown_pct, self.portfolio.total_equity
                )
            )

        df = self.buffers[sym].to_polars(sym)
        assert df is not None  # The caller has just added this bar
        calc = compute_atr(df, period=14)
        calc = compute_ema(calc, period=12, out_col="ema_1h")
        calc = compute_ema(calc, period=144, out_col="ema_12h")
        atr = float(calc["atr_14"][-1])
        self.latest_atrs[sym] = atr
        bullish = calc["ema_1h"][-1] > calc["ema_12h"][-1]
        self.last_crossover_state[sym] = "BULLISH" if bullish else "BEARISH"

        signal = self.alpha_strategy.generate_signal(sym, df)
        direction = 0
        if signal is not None:
            direction = 1 if signal.direction == SignalDirection.LONG else -1
        position = self.oms.tracker.get_position(sym)
        self._log(
            "candle",
            symbol=sym,
            bar_ms=bar_ms,
            close=bar.close,
            volume=bar.volume,
            taker_buy_volume=bar.taker_buy_volume,
            signal=direction,
            recovered=missed,
            quantity=position.quantity,
            equity=self.portfolio.total_equity,
        )
        self.last_closed_ms[sym] = bar_ms

        cooling = bar_ms - self.last_exit_ms.get(sym, 0) < self.trade_cooldown_sec * 1000
        if signal is not None and not position.is_open and not cooling:
            if missed:
                self._log("missed_signal", symbol=sym, bar_ms=bar_ms, signal=direction)
            else:
                stop_dist = max(atr * STOP_ATR_MULT, bar.close * MIN_STOP_PCT)
                await self._try_enter(sym, signal.direction, bar.close, stop_dist, bar_ms)

        if self.funding_due and (
            bar.timestamp.minute == 0 or any(d["to_ms"] is not None for d in self.funding_due)
        ):
            try:
                await self._settle_funding(bar_ms)
            except Exception as e:  # Stays due and is retried
                self._log("error", where="funding", error=repr(e))
        self._save_state()

    # ------------------------------------------------------------------
    # Entries, exits and funding
    # ------------------------------------------------------------------
    async def _try_enter(
        self, sym: str, direction: SignalDirection, price: float, stop_dist: float, bar_ms: int
    ) -> None:
        order = None
        if not self.halted:
            order = self.risk_manager.evaluate_signal(
                AlphaSignal(
                    symbol=sym,
                    direction=direction,
                    strategy_name=self.alpha_strategy.name,
                    metadata={"atr": stop_dist / STOP_ATR_MULT},
                ),
                self.portfolio,
                price,
            )
        if order is None:
            status = "HALTED" if self.halted else self.risk_manager.guard.current_status.value
            self._log("rejected", symbol=sym, bar_ms=bar_ms, side=direction.value, status=status)
            return
        self.planned[order.order_id] = {"stop_dist": stop_dist, "bar_ms": bar_ms}
        await self._record_order(order)
        await self.oms.submit_order(order, current_price=price)

    async def _check_exit(self, bar: BarData, missed: bool) -> None:
        """Stop loss first, then take profit, on the candle's range like the backtest."""
        pos = self.oms.tracker.get_position(bar.symbol)
        target = self.targets.get(bar.symbol)
        if not pos.is_open or target is None:
            return
        # The range counts only if the whole candle came after the entry.
        whole = _ms(bar) >= target["from_ms"]
        high, low = (bar.high, bar.low) if whole else (bar.close, bar.close)
        sl, tp = target["stop_loss"], target["take_profit"]
        # A price already beyond the stop fills there, not at the stop.
        seen = bar.open if missed else bar.close
        if pos.side == SignalDirection.LONG:
            hit_sl, hit_tp, sl_price = low <= sl, high >= tp, min(sl, seen)
        else:
            hit_sl, hit_tp, sl_price = high >= sl, low <= tp, max(sl, seen)
        if hit_sl:
            await self._close(bar.symbol, sl_price, "SL", _ms(bar))
        elif hit_tp:
            await self._close(bar.symbol, tp, "TP", _ms(bar))

    async def _close(self, sym: str, price: float, reason: str, bar_ms: int) -> None:
        pos = self.oms.tracker.get_position(sym)
        order = OrderRequest(
            order_id=f"close_{uuid.uuid4().hex[:8]}",
            symbol=sym,
            side=OrderSide.SELL if pos.side == SignalDirection.LONG else OrderSide.BUY,
            order_type=OrderType.MARKET,
            quantity=abs(pos.quantity),
            price=price,
            client_tag=reason,
        )
        self.closing[order.order_id] = {"reason": reason, "bar_ms": bar_ms}
        await self.oms.submit_order(order, current_price=price)

    async def _settle_funding(self, now_ms: int) -> None:
        """Charge the actual funding of every holding period up to now_ms (or its exit)."""
        for due in list(self.funding_due):
            end = now_ms if due["to_ms"] is None else due["to_ms"]
            if end > due["from_ms"]:
                sym = due["symbol"]
                for t, rate, mark in await asyncio.to_thread(
                    fetch_funding, sym, due["from_ms"], end
                ):
                    cost = due["quantity"] * rate * (mark or self.latest_prices[sym])
                    self.oms.tracker.total_realized_pnl -= cost
                    self.funding_paid += cost
                    self._log("funding", symbol=sym, time_ms=t, rate=rate, mark=mark, cost=cost)
                due["from_ms"] = end
            if due["to_ms"] is not None:
                self.funding_due.remove(due)
        self._update_portfolio()

    async def _record_order(self, order: OrderRequest) -> None:
        try:
            await self.state_mgr.record_order(order, OrderStatus.ACCEPTED)
        except Exception as e:
            self._log("error", where="sqlite_order", error=repr(e))

    async def _on_fill_event(self, fill: FillEvent) -> None:
        """Update the account and save it before anything that can wait or fail."""
        sym = fill.symbol
        pos = self.oms.tracker.get_position(sym)
        ctx = self.closing.pop(fill.order_id, None)
        if ctx is None:
            alert = self._book_entry(fill, self.planned.pop(fill.order_id))
        else:
            alert = self._book_exit(fill, ctx, pos.entry_price)
        self._save_state()
        self._alert(alert)

        self.last_fill_summary = (
            f"⚡ {fill.side.value} {fill.filled_quantity:.4f} {sym} @ ${fill.filled_price:,.2f} "
            f"(Fee: ${fill.fee:.2f} | Slippage: ${fill.slippage:.2f})"
        )
        print(f"\n🔔 {self.last_fill_summary}", flush=True)
        self.metrics.record_fill(fill)
        try:
            await self.state_mgr.record_fill(fill)
            await self.state_mgr.record_portfolio_snapshot(self.portfolio)
        except Exception as e:
            self._log("error", where="sqlite_fill", error=repr(e))

    def _log_fill(self, fill: FillEvent, kind: str, side: str, **fields: Any) -> None:
        self._log(
            "fill",
            kind=kind,
            symbol=fill.symbol,
            side=side,
            order_side=fill.side.value,
            order_id=fill.order_id,
            price=fill.filled_price,
            quantity=fill.filled_quantity,
            fee=fill.fee,
            **fields,
        )

    def _book_entry(self, fill: FillEvent, plan: dict[str, Any]) -> Coroutine[Any, Any, bool]:
        sign = 1 if fill.side == OrderSide.BUY else -1
        target = {
            "stop_loss": fill.filled_price - sign * plan["stop_dist"],
            "take_profit": fill.filled_price + sign * plan["stop_dist"] * RISK_REWARD,
            "from_ms": plan["bar_ms"] + BAR_MS,
            "entry_fee": fill.fee,
        }
        self.targets[fill.symbol] = target
        self.funding_due.append(
            {
                "symbol": fill.symbol,
                "quantity": sign * fill.filled_quantity,
                "from_ms": target["from_ms"],
                "to_ms": None,
            }
        )
        self._update_portfolio()
        self._log_fill(
            fill,
            "open",
            "LONG" if sign == 1 else "SHORT",
            bar_ms=plan["bar_ms"],
            stop_loss=target["stop_loss"],
            take_profit=target["take_profit"],
        )
        return self.notifier.notify_trade_open(
            symbol=fill.symbol,
            side=fill.side.value,
            entry_price=fill.filled_price,
            quantity=fill.filled_quantity,
            position_value=fill.filled_quantity * fill.filled_price,
            stop_loss=target["stop_loss"],
            take_profit=target["take_profit"],
            strategy_name=self.alpha_strategy.name,
            fees=fill.fee,
        )

    def _book_exit(
        self, fill: FillEvent, ctx: dict[str, Any], entry_price: float
    ) -> Coroutine[Any, Any, bool]:
        sym, sign = fill.symbol, 1 if fill.side == OrderSide.SELL else -1
        side = "LONG" if sign == 1 else "SHORT"
        target = self.targets.pop(sym)
        self.last_exit_ms[sym] = ctx["bar_ms"]
        for due in self.funding_due:
            if due["symbol"] == sym and due["to_ms"] is None:
                due["to_ms"] = ctx["bar_ms"]
        # Net of both fees; funding is booked separately
        pnl = (fill.filled_price - entry_price) * fill.filled_quantity * sign
        pnl -= fill.fee + target["entry_fee"]
        if pnl > 0:
            self.win_count += 1
        else:
            self.loss_count += 1
        self.metrics.record_trade_outcome(pnl > 0, self.win_count, self.loss_count)
        self._update_portfolio()
        self._log_fill(fill, "close", side, bar_ms=ctx["bar_ms"], reason=ctx["reason"], pnl=pnl)
        return self.notifier.notify_trade_close(
            symbol=sym,
            closed_side=side,
            entry_price=entry_price,
            exit_price=fill.filled_price,
            quantity=fill.filled_quantity,
            realized_pnl=pnl,
            exit_reason=ctx["reason"],
            total_equity=self.portfolio.total_equity,
            fees=fill.fee,
            slippage=fill.slippage,
            win_count=self.win_count,
            loss_count=self.loss_count,
        )

    async def _dashboard_loop(self) -> None:
        """Refresh the terminal and Prometheus every 2 seconds."""
        while self._running:
            await asyncio.sleep(2.0)
            try:
                self._update_portfolio()
                self.metrics.record_portfolio(
                    self.portfolio,
                    realized_pnl=self.oms.tracker.total_realized_pnl,
                    unrealized_pnl=sum(p.unrealized_pnl for p in self.portfolio.positions.values()),
                )
                if not self.quiet:
                    self._render_dashboard()
            except Exception as e:
                logger.error("Dashboard error: %s", e)

    async def _run_demo_trade_flow(self, sym: str, price: float, bar_ms: int) -> None:
        """Open and close one LONG (win) and one SHORT (loss) to check alerts, metrics and accounting."""
        stop_dist = price * MIN_STOP_PCT
        for direction, reason, move in (
            (SignalDirection.LONG, "TP", 0.5),
            (SignalDirection.SHORT, "SL", 0.5),
        ):
            await asyncio.sleep(4.0)
            await self._try_enter(sym, direction, price, stop_dist, bar_ms)
            await asyncio.sleep(6.0)
            pos = self.oms.tracker.get_position(sym)
            if pos.is_open:
                await self._close(sym, pos.entry_price + stop_dist * move, reason, bar_ms)
        print("\n🎉 Demo finished: 1 LONG win, 1 SHORT loss.\n", flush=True)

    def _render_dashboard(self) -> None:
        """Print clean institutional status dashboard."""
        realized_pnl = self.oms.tracker.total_realized_pnl
        positions = self.oms.get_positions()
        unrealized_pnl = sum(p.unrealized_pnl for p in positions.values())
        total_equity = self.portfolio.initial_capital + realized_pnl + unrealized_pnl

        pnl_sign = "+" if unrealized_pnl >= 0 else "-"
        total_trades = self.win_count + self.loss_count
        win_rate = (self.win_count / total_trades * 100.0) if total_trades > 0 else 0.0

        print("\n" + "=" * 80)
        print(f"📊 MULTIQUANT PAPER TRADING MONITOR — {datetime.now(timezone.utc).strftime('%H:%M:%S UTC')}")
        print("=" * 80)
        print(
            f"💰 Total Equity : ${total_equity:,.2f} | Cash: ${self.portfolio.cash:,.2f}\n"
            f"📈 Realized PnL : ${realized_pnl:+,.2f} | Unrealized PnL: {pnl_sign}${abs(unrealized_pnl):,.2f}\n"
            f"🎯 Win Rate     : {win_rate:.1f}% ({self.win_count} Wins / {self.loss_count} Losses) | Trades: {total_trades}\n"
            f"🛡️ Circuit Breaker: {self.risk_manager.guard.current_status.value} (Max Drawdown: {self.portfolio.drawdown_pct * 100:.2f}%)"
        )
        print("-" * 80)
        print("🛒 ACTIVE POSITIONS:")
        open_count = 0
        for sym, p in positions.items():
            if p.is_open:
                open_count += 1
                curr_price = self.latest_prices.get(sym, p.current_price)
                p.current_price = curr_price
                print(
                    f"   • {sym:<8}: {p.side.value:<5} {abs(p.quantity):.4f} units | "
                    f"Entry: ${p.entry_price:,.2f} | Mark: ${curr_price:,.2f} | "
                    f"PnL: ${p.unrealized_pnl:+,.2f}"
                )
        if open_count == 0:
            print("   (No active positions. Scanning for 5-minute squeeze setups...)")

        print("-" * 80)
        print("📡 LIVE MARKET PRICES & 5-MIN ATR VOLATILITY:")
        for sym, price in self.latest_prices.items():
            atr = self.latest_atrs.get(sym, 0.0)
            state = self.last_crossover_state.get(sym, "WARMING_UP")
            print(f"   • {sym:<8}: ${price:,.2f} | 5m ATR: ${atr:.2f} | Trend: {state}")

        print("-" * 80)
        print(f"🔔 LAST EXECUTION RECEIPT:\n   {self.last_fill_summary}")
        print("=" * 80)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="MultiQuant Institutional Live Paper Trading",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "capital_pos",
        nargs="?",
        type=float,
        default=None,
        help="Initial capital in USD (e.g. 50, 100, 500)",
    )
    parser.add_argument(
        "--capital",
        "-c",
        type=float,
        default=None,
        help="Initial capital in USD (e.g. --capital 50)",
    )
    parser.add_argument(
        "--symbols",
        "-s",
        type=str,
        default=None,
        help="Comma-separated trading symbols (e.g. 'BTCUSDT,ETHUSDT')",
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        default=COOLDOWN_SEC,
        help="Trade cooldown in seconds per asset",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run an automated test trade on startup to immediately verify Discord and Grafana sync",
    )

    parser.add_argument("--run-dir", type=Path, default=None, help="Account folder")
    parser.add_argument("--metrics-port", type=int, default=None, help="Prometheus port")
    parser.add_argument("--quiet", action="store_true", help="No terminal dashboard")
    args = parser.parse_args()

    chosen_capital = (
        args.capital
        if args.capital is not None
        else (args.capital_pos if args.capital_pos is not None else settings.INITIAL_CAPITAL)
    )
    chosen_symbols = (
        [s.strip().upper() for s in args.symbols.split(",")]
        if args.symbols
        else settings.DEFAULT_SYMBOLS
    )

    app = PaperTradingApp(
        symbols=chosen_symbols,
        initial_capital=chosen_capital,
        trade_cooldown_sec=args.cooldown,
        demo_mode=args.demo,
        run_dir=args.run_dir,
        metrics_port=args.metrics_port,
        quiet=args.quiet,
    )
    try:
        asyncio.run(app.start())
    except KeyboardInterrupt:
        pass
