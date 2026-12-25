"""
MultiQuant: Central Production Orchestrator.
Integrates all 6 decoupled layers into an asynchronous institutional event loop:
- Layer 1: Market Connectivity (WebSockets)
- Layer 2: Alpha Engine (Polars)
- Layer 3: Risk & Position Sizing (Volatility/ATR)
- Layer 4: Order Management System (Simulated OMS)
- Layer 5: State & Persistence (SQLite WAL + Redis Cache)
- Layer 6: Monitoring & Alerting (Discord + Prometheus/Grafana)
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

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
    TickData,
)
from src.layer1_connectivity.websocket_client import BinanceWebSocketFeed
from src.layer2_alpha.engine import AlphaEngine
from src.layer2_alpha.strategies import BollingerMeanReversionAlpha, TrendVolatilityAlpha
from src.layer3_risk.risk_manager import PreTradeRiskManager
from src.layer4_oms.oms_engine import OMSEngine
from src.layer5_state.state_manager import StateManager
from src.layer6_monitoring.discord_notifier import DiscordNotifier
from src.layer6_monitoring.metrics import MetricsCollector

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Configure Root Logging
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
)
logger = logging.getLogger("multiquant.main")


class MultiQuantEngine:
    """End-to-end quantitative trading application."""

    def __init__(self) -> None:
        logger.info("Initializing MultiQuant Trading System...")

        # Layer 6: Monitoring & Metrics
        self.metrics = MetricsCollector(port=settings.PROMETHEUS_METRICS_PORT)
        self.notifier = DiscordNotifier(webhook_url=settings.DISCORD_WEBHOOK_URL)

        # Layer 5: State & Persistence
        self.state_mgr = StateManager(
            db_path=settings.SQLITE_DB_PATH,
            redis_host=settings.REDIS_HOST,
            redis_port=settings.REDIS_PORT,
            redis_password=settings.REDIS_PASSWORD,
        )

        # Layer 4: Order Management System (OMS)
        self.oms = OMSEngine(on_fill=self._handle_fill_event)

        # Layer 3: Risk Manager & Position Sizer
        self.risk_manager = PreTradeRiskManager()

        # Layer 2: Alpha Engine with Polars
        self.alpha_engine = AlphaEngine(on_signal=self._handle_alpha_signal)
        self.alpha_engine.register_strategy(TrendVolatilityAlpha())
        self.alpha_engine.register_strategy(BollingerMeanReversionAlpha())

        # Layer 1: Market Connectivity Feed
        self.feed = BinanceWebSocketFeed(
            symbols=settings.DEFAULT_SYMBOLS,
            stream_type="kline_5m",
            on_bar=self._handle_market_bar,
        )

        # Portfolio Balance Tracking
        cap = settings.INITIAL_CAPITAL
        self.portfolio = PortfolioState(
            total_equity=cap,
            cash=cap,
            initial_capital=cap,
            peak_equity=cap,
        )

        self._entry_orders: dict[str, OrderRequest] = {}
        self.win_count = 0
        self.loss_count = 0
        self._running = False

    async def start(self) -> None:
        """Start all subsystem layers concurrently."""
        self._running = True

        # 1. Start Prometheus HTTP server
        self.metrics.start_server()

        # 2. Connect Database & State Cache
        await self.state_mgr.initialize()

        # 3. Synchronize Initial Portfolio
        await self.state_mgr.record_portfolio_snapshot(self.portfolio)
        self.metrics.record_portfolio(self.portfolio)

        # 4. Connect Market Data WebSocket Feed
        logger.info("Starting Layer 1 Market Feed for symbols: %s", settings.DEFAULT_SYMBOLS)
        await self.feed.connect()

        logger.info("✅ MultiQuant 6-Layer Architecture is running live!")

    async def stop(self) -> None:
        """Gracefully shut down all trading layers."""
        logger.info("Shutting down MultiQuant engine...")
        self._running = False

        await self.feed.disconnect()
        await self.state_mgr.shutdown()
        await self.notifier.close()
        logger.info("MultiQuant shutdown completed cleanly.")

    async def _handle_market_tick(self, tick: TickData) -> None:
        """Update metrics, cache and resting exits with the latest price."""
        # 1. Update Metrics
        self.metrics.record_tick(tick)

        # 2. Update Fast Cache
        await self.state_mgr.cache_market_tick(tick)

        # 3. Trigger resting stop loss / take profit orders (fills arrive via on_fill)
        await self.oms.process_market_tick(tick)

    async def _handle_market_bar(self, bar: BarData) -> None:
        """Every update checks exits; only a closed candle reaches the Alpha Engine."""
        await self._handle_market_tick(
            TickData(
                symbol=bar.symbol,
                bid_price=bar.close,
                ask_price=bar.close,
                last_price=bar.close,
                volume=bar.volume,
            )
        )
        if bar.is_closed:
            await self.alpha_engine.on_bar(bar)

    async def _handle_alpha_signal(self, signal: AlphaSignal) -> None:
        """Route AlphaSignal from Layer 2 through Layer 3 Pre-Trade Risk Manager."""
        position = self.oms.get_positions().get(signal.symbol)
        if position is not None and position.is_open:
            return  # One position per symbol; its stop loss / take profit handles the exit

        current_tick = await self.state_mgr.get_latest_tick(signal.symbol)
        if current_tick is None:
            return

        # Pre-Trade Risk Validation & ATR Sizing
        approved_order = self.risk_manager.evaluate_signal(
            signal,
            self.portfolio,
            current_price=current_tick.last_price,
        )

        if approved_order is not None:
            # Record order into State & Metrics
            await self.state_mgr.record_order(approved_order, status=OrderStatus.ACCEPTED)
            self.metrics.record_order(approved_order)

            # Submit order to Layer 4 OMS
            self._entry_orders[approved_order.order_id] = approved_order
            await self.oms.submit_order(approved_order, current_price=current_tick.last_price)

    async def _handle_fill_event(self, fill: FillEvent) -> None:
        """Handle execution fill receipt from Layer 4 OMS."""
        # Exits first, so a storage or webhook failure cannot leave a position unprotected
        entry = self._entry_orders.pop(fill.order_id, None)
        if entry is not None:
            await self._place_exit_orders(entry, fill)
        else:
            self._cancel_exit_orders(fill.symbol)

        # Record fill to SQLite
        await self.state_mgr.record_fill(fill)

        self.metrics.record_fill(fill)

        # Update Portfolio State
        realized_pnl = self.oms.tracker.total_realized_pnl
        self.portfolio.positions = self.oms.tracker.get_all_positions()
        unrealized_pnl = sum(p.unrealized_pnl for p in self.portfolio.positions.values())
        self.portfolio.total_equity = self.portfolio.initial_capital + realized_pnl + unrealized_pnl

        # Persist snapshot
        await self.state_mgr.record_portfolio_snapshot(self.portfolio)
        self.metrics.record_portfolio(self.portfolio, realized_pnl=realized_pnl)

        if entry is not None:
            await self._report_entry(entry, fill)
        else:
            await self._report_exit(fill)

    async def _place_exit_orders(self, entry: OrderRequest, fill: FillEvent) -> None:
        """Place the stop loss and take profit that protect a new position."""
        exit_side = OrderSide.SELL if fill.side == OrderSide.BUY else OrderSide.BUY
        for order_type, suffix, limit, stop in (
            (OrderType.STOP_LOSS, "sl", None, entry.stop_price),
            (OrderType.LIMIT, "tp", entry.take_profit_price, None),
        ):
            await self.oms.submit_order(
                OrderRequest(
                    order_id=f"{entry.order_id}_{suffix}",
                    symbol=fill.symbol,
                    side=exit_side,
                    order_type=order_type,
                    quantity=fill.filled_quantity,
                    price=limit,
                    stop_price=stop,
                ),
                current_price=fill.filled_price,
            )

    def _cancel_exit_orders(self, symbol: str) -> None:
        """Cancel the exit order that did not trigger."""
        for order in self.oms.get_open_orders():
            if order.symbol == symbol:
                self.oms.cancel_order(order.order_id)

    async def _report_entry(self, entry: OrderRequest, fill: FillEvent) -> None:
        await self.notifier.notify_trade_open(
            symbol=fill.symbol,
            side=fill.side.value,
            entry_price=fill.filled_price,
            quantity=fill.filled_quantity,
            position_value=fill.filled_quantity * fill.filled_price,
            stop_loss=entry.stop_price,
            take_profit=entry.take_profit_price,
            strategy_name=(entry.client_tag or "").split("|")[0],
            fees=fill.fee,
        )

    async def _report_exit(self, fill: FillEvent) -> None:
        entry_price = self.oms.get_positions()[fill.symbol].entry_price
        sign = 1 if fill.side == OrderSide.SELL else -1
        trade_pnl = (fill.filled_price - entry_price) * fill.filled_quantity * sign - fill.fee
        is_win = trade_pnl > 0
        if is_win:
            self.win_count += 1
        else:
            self.loss_count += 1
        self.metrics.record_trade_outcome(is_win, self.win_count, self.loss_count)

        await self.notifier.notify_trade_close(
            symbol=fill.symbol,
            closed_side="LONG" if sign == 1 else "SHORT",
            entry_price=entry_price,
            exit_price=fill.filled_price,
            quantity=fill.filled_quantity,
            realized_pnl=trade_pnl,
            exit_reason="Stop Loss" if fill.order_id.endswith("_sl") else "Take Profit",
            total_equity=self.portfolio.total_equity,
            fees=fill.fee,
            slippage=fill.slippage,
            win_count=self.win_count,
            loss_count=self.loss_count,
        )


async def main() -> None:
    engine = MultiQuantEngine()
    loop = asyncio.get_running_loop()

    # Graceful shutdown handler
    stop_event = asyncio.Event()

    def signal_handler() -> None:
        logger.info("Signal received, initiating shutdown...")
        stop_event.set()

    if sys.platform != "win32":
        for s in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(s, signal_handler)

    try:
        await engine.start()
        if sys.platform == "win32":
            # On Windows, keep running until cancelled
            while not stop_event.is_set():
                await asyncio.sleep(0.5)
        else:
            await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await engine.stop()


if __name__ == "__main__":
    asyncio.run(main())
