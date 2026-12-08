"""
Live Paper Trading & Hourly Monitoring Engine for China A-Shares.
- Allocates RMB 100,000 per stock across the watchlist (9 stocks = RMB 900,000 total).
- Uses daily history starting from 2021-01-01 merged with live intraday quotes
  to evaluate DualRegimeAdaptiveStrategy signals and multi-stage risk/profit exits.
- Honors A-share T+1 settlement, 100-share lot sizing, commission, transfer fee, and stamp duty.
- Dispatches WeChat alerts on every Buy/Sell execution and a daily closing table report after 15:05.
"""

import os
import sys
import json
import time
import ctypes
import threading
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, Tuple

from config import TradingConfig
from core.data_feed import load_stock_data_with_live, resolve_stock_name
from core.indicators import add_all_indicators
from core.strategy import DualRegimeAdaptiveStrategy
from core.engine import BacktestEngine
from core.watchlist import load_watchlist
from core.notifier import send_wechat_message

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
PORTFOLIO_FILE = os.path.join(DATA_DIR, "paper_portfolio.json")
LATEST_REPORT_MD = os.path.join(DATA_DIR, "daily_closing_report_latest.md")

INITIAL_CASH_PER_STOCK = 100_000.0
DATA_START_DATE = "2021-01-01"


def _default_account(code: str, name: str, initial_cash: float = INITIAL_CASH_PER_STOCK) -> Dict[str, Any]:
    return {
        "code": code,
        "name": name,
        "initial_cash": initial_cash,
        "cash": initial_cash,
        "shares_held": 0,
        "shares_available": 0,
        "shares_frozen": 0,
        "entry_price": 0.0,
        "entry_date": "",
        "highest_price_seen": 0.0,
        "last_price": 0.0,
        "prev_close": 0.0,
        "pct_change": 0.0,
        "quote_time": "",
        "quote_date": "",
        "last_settlement_date": "",
        "realized_pnl": 0.0,
        "total_fees": 0.0,
        "signal_status": "待扫描",
        "is_bull_regime": False,
        "trailing_stop_price": 0.0,
        "sma_20": 0.0,
        "sma_60": 0.0,
        "rsi": 0.0,
        "macd_hist": 0.0,
    }


def _is_a_share_trading_window(now: datetime) -> bool:
    """Check if `now` falls inside A-share continuous trading hours (Mon-Fri 09:30-11:30, 13:00-15:00)."""
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    morning = (9 * 60 + 30) <= hm <= (11 * 60 + 30)
    afternoon = (13 * 60 + 0) <= hm <= (15 * 60 + 0)
    return morning or afternoon


def _is_after_market_close(now: datetime) -> bool:
    """Check if `now` is on a weekday at or after 15:05."""
    if now.weekday() >= 5:
        return False
    return (now.hour * 60 + now.minute) >= (15 * 60 + 5)


class PaperTradingManager:
    """Manages the persistent multi-stock simulated portfolio and automated checks."""

    def __init__(self):
        self._lock = threading.Lock()
        self._scheduler_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    def _default_portfolio(self) -> Dict[str, Any]:
        watchlist = load_watchlist()
        accounts = {}
        for item in watchlist:
            code = item["code"]
            name = item.get("name") or resolve_stock_name(code)
            accounts[code] = _default_account(code, name, INITIAL_CASH_PER_STOCK)

        return {
            "version": "2.2",
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "data_start_date": DATA_START_DATE,
            "initial_cash_per_stock": INITIAL_CASH_PER_STOCK,
            "strategy_params": {
                "take_profit_pct": 0.08,
                "stop_loss_pct": 0.03,
                "atr_multiplier": 2.2,
                "max_position_pct": 0.95,
                "enable_regime_filter": True,
                "enable_oversold_swing": True,
            },
            "accounts": accounts,
            "trades": [],
            "daily_reports": [],
            "last_hourly_check": "",
            "last_hourly_epoch": 0.0,
            "last_daily_report_date": "",
        }

    def load_portfolio(self) -> Dict[str, Any]:
        """Load persistent portfolio and sync with current watchlist."""
        os.makedirs(DATA_DIR, exist_ok=True)
        portfolio = None
        if os.path.exists(PORTFOLIO_FILE):
            try:
                with open(PORTFOLIO_FILE, "r", encoding="utf-8") as f:
                    portfolio = json.load(f)
            except Exception as e:
                print(f"[PaperTrader] Error reading {PORTFOLIO_FILE}: {e}")

        if not isinstance(portfolio, dict) or "accounts" not in portfolio:
            portfolio = self._default_portfolio()
            self.save_portfolio(portfolio)
            return portfolio

        # Sync accounts with current watchlist
        watchlist = load_watchlist()
        watch_map = {item["code"]: item.get("name") or resolve_stock_name(item["code"]) for item in watchlist}
        changed = False
        for code, name in watch_map.items():
            if code not in portfolio["accounts"]:
                portfolio["accounts"][code] = _default_account(code, name, INITIAL_CASH_PER_STOCK)
                changed = True
            elif portfolio["accounts"][code].get("name") != name:
                portfolio["accounts"][code]["name"] = name
                changed = True

        # Remove flat accounts no longer in watchlist
        for code in list(portfolio["accounts"].keys()):
            if code not in watch_map and portfolio["accounts"][code].get("shares_held", 0) == 0:
                del portfolio["accounts"][code]
                changed = True

        if changed:
            self.save_portfolio(portfolio)
        return portfolio

    def save_portfolio(self, portfolio: Dict[str, Any]) -> None:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(PORTFOLIO_FILE, "w", encoding="utf-8") as f:
            json.dump(portfolio, f, ensure_ascii=False, indent=2)

    def reset_portfolio(self) -> Dict[str, Any]:
        with self._lock:
            portfolio = self._default_portfolio()
            self.save_portfolio(portfolio)
            return self._build_summary(portfolio)

    def update_strategy_params(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            portfolio = self.load_portfolio()
            params = portfolio.setdefault("strategy_params", {})
            for k in ("take_profit_pct", "stop_loss_pct", "atr_multiplier", "max_position_pct"):
                if k in updates:
                    params[k] = float(updates[k])
            for k in ("enable_regime_filter", "enable_oversold_swing"):
                if k in updates:
                    params[k] = bool(updates[k])
            self.save_portfolio(portfolio)
            return params

    def _build_config(self, params: Dict[str, Any]) -> TradingConfig:
        return TradingConfig(
            initial_cash=INITIAL_CASH_PER_STOCK,
            take_profit_pct=float(params.get("take_profit_pct", 0.08)),
            stop_loss_pct=float(params.get("stop_loss_pct", 0.03)),
            atr_multiplier=float(params.get("atr_multiplier", 2.2)),
            max_position_pct=float(params.get("max_position_pct", 0.95)),
            enable_regime_filter=bool(params.get("enable_regime_filter", True)),
            enable_oversold_swing=bool(params.get("enable_oversold_swing", True)),
        )

    def _settle_t_plus_1(self, acc: Dict[str, Any], market_date: str) -> None:
        """Unlock T+1 frozen shares once market_date advances beyond last_settlement_date."""
        if not market_date:
            return
        last_settle = acc.get("last_settlement_date", "")
        if market_date > last_settle:
            if acc.get("shares_frozen", 0) > 0:
                acc["shares_available"] = acc.get("shares_available", 0) + acc["shares_frozen"]
                acc["shares_frozen"] = 0
            acc["last_settlement_date"] = market_date

    def _evaluate_single_stock(
        self,
        acc: Dict[str, Any],
        config: TradingConfig,
        strategy: DualRegimeAdaptiveStrategy,
        engine: BacktestEngine,
        allow_trade: bool = True,
        trade_events: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        code = acc["code"]
        df, quote = load_stock_data_with_live(code=code, start_date=DATA_START_DATE)
        if df is None or len(df) < 10:
            acc["signal_status"] = "数据不足"
            return

        df_ind = add_all_indicators(
            df,
            fast_ema=config.fast_ema,
            slow_ema=config.slow_ema,
            macd_signal=config.macd_signal,
            atr_period=config.atr_period,
            rsi_period=config.rsi_period,
            sma_fast=config.sma_fast,
            sma_trend=config.sma_trend,
        )
        df_sig = strategy.generate_signals(df_ind)
        latest = df_sig.iloc[-1]

        bar_date = str(latest["date"])[:10]
        cur_price = float(quote["price"]) if quote and quote.get("price") else float(latest["close"])
        high_p = float(quote["high"]) if quote and quote.get("high") else float(latest["high"])
        low_p = float(quote["low"]) if quote and quote.get("low") else float(latest["low"])
        prev_close = float(quote["prev_close"]) if quote and quote.get("prev_close") else float(df_sig.iloc[-2]["close"])
        pct_change = float(quote["pct_change"]) if quote and "pct_change" in quote else float(latest.get("pct_change", 0.0))
        quote_time = str(quote.get("time", "15:00:00")) if quote else "15:00:00"
        quote_date = str(quote.get("date", bar_date)) if quote else bar_date

        atr_val = float(latest.get("atr", cur_price * 0.02))
        sma20_val = float(latest.get("sma_20", cur_price))
        sma60_val = float(latest.get("sma_60", cur_price))
        rsi_val = float(latest.get("rsi", 50.0))
        macd_hist_val = float(latest.get("macd_hist", 0.0))
        is_bull = bool(latest.get("is_bull_regime", False))
        buy_trend = bool(latest.get("raw_buy_trend", False))
        buy_oversold = bool(latest.get("raw_buy_oversold", False))
        buy_signal = bool(latest.get("raw_buy_signal", False))

        # Update quote metadata
        acc["last_price"] = round(cur_price, 3)
        acc["prev_close"] = round(prev_close, 3)
        acc["pct_change"] = round(pct_change, 2)
        acc["quote_date"] = quote_date
        acc["quote_time"] = quote_time
        acc["sma_20"] = round(sma20_val, 3)
        acc["sma_60"] = round(sma60_val, 3)
        acc["rsi"] = round(rsi_val, 2)
        acc["macd_hist"] = round(macd_hist_val, 4)
        acc["is_bull_regime"] = is_bull

        # T+1 morning unlock
        self._settle_t_plus_1(acc, quote_date)

        # Warmup guard (for brand-new IPOs with < 60 bars, still allow oversold if >= 20 bars, or wait 60 bars for full regime)
        has_warmup = len(df_sig) >= 60

        # Track highest price if holding
        if acc["shares_held"] > 0:
            acc["highest_price_seen"] = max(float(acc.get("highest_price_seen", cur_price)), high_p, cur_price)
            acc["trailing_stop_price"] = round(acc["highest_price_seen"] - (atr_val * config.atr_multiplier), 3)
        else:
            acc["trailing_stop_price"] = 0.0

        # Check SELL if holding & T+1 available
        if allow_trade and acc["shares_held"] > 0 and acc["shares_available"] > 0:
            exit_decision = engine.evaluate_exit_rule(
                entry_price=float(acc["entry_price"]),
                highest_price_seen=float(acc["highest_price_seen"]),
                high_p=high_p,
                low_p=low_p,
                close_p=cur_price,
                atr_val=atr_val,
                sma20_val=sma20_val,
                is_live=True,
            )
            if exit_decision is not None:
                sell_shares = int(acc["shares_available"])
                exec_sell_price = round(float(exit_decision["exit_price"]), 3)
                exit_reason = exit_decision["exit_reason"]
                gross_proceeds = sell_shares * exec_sell_price
                fees = engine.calculate_sell_fees(gross_proceeds)
                net_proceeds = gross_proceeds - fees

                entry_p = float(acc["entry_price"])
                invested = sell_shares * entry_p
                net_pnl = (exec_sell_price - entry_p) * sell_shares - fees
                ret_pct = (net_pnl / invested) * 100.0 if invested > 0 else 0.0

                acc["cash"] = round(float(acc["cash"]) + net_proceeds, 2)
                acc["realized_pnl"] = round(float(acc.get("realized_pnl", 0.0)) + net_pnl, 2)
                acc["total_fees"] = round(float(acc.get("total_fees", 0.0)) + fees, 2)
                acc["shares_held"] = 0
                acc["shares_available"] = 0
                acc["shares_frozen"] = 0
                acc["entry_price"] = 0.0
                acc["entry_date"] = ""
                acc["highest_price_seen"] = 0.0
                acc["trailing_stop_price"] = 0.0
                acc["signal_status"] = f"已卖出 ({exit_reason})"

                event = {
                    "action": "SELL",
                    "timestamp": f"{quote_date} {quote_time}",
                    "code": code,
                    "name": acc["name"],
                    "price": exec_sell_price,
                    "shares": sell_shares,
                    "amount": round(gross_proceeds, 2),
                    "fees": round(fees, 2),
                    "net_pnl": round(net_pnl, 2),
                    "return_pct": round(ret_pct, 2),
                    "reason": exit_reason,
                }
                if trade_events is not None:
                    trade_events.append(event)

                md = (
                    f"- **标的**: {acc['name']} (`{code}`)\n"
                    f"- **操作**: 🟢 **卖出平仓**\n"
                    f"- **触发原因**: {exit_reason}\n"
                    f"- **成交价格**: ¥{exec_sell_price:.2f}（卖出 {sell_shares} 股）\n"
                    f"- **本笔净盈亏**: **{'+' if net_pnl >= 0 else ''}¥{net_pnl:,.2f}**（{'+' if ret_pct >= 0 else ''}{ret_pct:.2f}%）\n"
                    f"- **单股账户余额**: ¥{acc['cash']:,.2f}\n"
                    f"- **触发时间**: {quote_date} {quote_time}"
                )
                send_wechat_message(f"🟢 卖出信号：{acc['name']}({code}) {ret_pct:+.2f}%", md, event_type="SELL")
                return

        # Check BUY if flat
        if allow_trade and acc["shares_held"] == 0 and has_warmup and buy_signal:
            exec_buy_price = round(cur_price * (1.0 + config.slippage_pct), 3)
            budget = float(acc["cash"]) * config.max_position_pct
            buy_shares = (int(budget / exec_buy_price) // config.lot_size) * config.lot_size

            if buy_shares >= config.lot_size:
                gross_cost = buy_shares * exec_buy_price
                fees = engine.calculate_buy_fees(gross_cost)
                if float(acc["cash"]) >= (gross_cost + fees):
                    reason = "顺势动量突破 (Mode A)" if buy_trend else "恐慌超跌反弹 (Mode B)"
                    acc["cash"] = round(float(acc["cash"]) - gross_cost - fees, 2)
                    acc["shares_held"] = buy_shares
                    acc["shares_frozen"] = buy_shares
                    acc["shares_available"] = 0
                    acc["entry_price"] = exec_buy_price
                    acc["entry_date"] = quote_date
                    acc["highest_price_seen"] = max(high_p, cur_price)
                    acc["trailing_stop_price"] = round(acc["highest_price_seen"] - (atr_val * config.atr_multiplier), 3)
                    acc["total_fees"] = round(float(acc.get("total_fees", 0.0)) + fees, 2)
                    acc["signal_status"] = f"已买入 ({reason})"

                    event = {
                        "action": "BUY",
                        "timestamp": f"{quote_date} {quote_time}",
                        "code": code,
                        "name": acc["name"],
                        "price": exec_buy_price,
                        "shares": buy_shares,
                        "amount": round(gross_cost, 2),
                        "fees": round(fees, 2),
                        "net_pnl": 0.0,
                        "return_pct": 0.0,
                        "reason": reason,
                    }
                    if trade_events is not None:
                        trade_events.append(event)

                    md = (
                        f"- **标的**: {acc['name']} (`{code}`)\n"
                        f"- **操作**: 🔴 **买入开仓**\n"
                        f"- **触发模式**: {reason}\n"
                        f"- **成交价格**: ¥{exec_buy_price:.2f}（买入 {buy_shares} 股 / 约 ¥{gross_cost:,.2f}）\n"
                        f"- **剩余现金**: ¥{acc['cash']:,.2f}\n"
                        f"- **T+1 提示**: 今日买入冻结，次一交易日起可卖出\n"
                        f"- **触发时间**: {quote_date} {quote_time}"
                    )
                    send_wechat_message(f"🔴 买入信号：{acc['name']}({code}) ¥{exec_buy_price:.2f}", md, event_type="BUY")
                    return

        # Descriptive status when no trade fired
        if acc["shares_held"] > 0:
            t1_tag = "T+1锁定中" if acc["shares_available"] == 0 else "持仓待涨"
            acc["signal_status"] = t1_tag
        elif not has_warmup:
            acc["signal_status"] = f"新股预热 ({len(df_sig)}/60日)"
        elif buy_signal:
            acc["signal_status"] = "触发买点(非交易执行)"
        elif is_bull:
            acc["signal_status"] = "多头趋势·待共振买点"
        else:
            acc["signal_status"] = "空头/震荡·空仓避险"

    def _compute_account_row(self, acc: Dict[str, Any]) -> Dict[str, Any]:
        price = float(acc.get("last_price", 0.0))
        shares = int(acc.get("shares_held", 0))
        cash = float(acc.get("cash", INITIAL_CASH_PER_STOCK))
        init_cash = float(acc.get("initial_cash", INITIAL_CASH_PER_STOCK))
        market_val = round(shares * price, 2)
        total_equity = round(cash + market_val, 2)
        total_pnl = round(total_equity - init_cash, 2)
        total_ret_pct = round((total_pnl / init_cash) * 100.0, 2) if init_cash > 0 else 0.0
        entry_p = float(acc.get("entry_price", 0.0))
        unrealized_pct = round(((price - entry_p) / entry_p) * 100.0, 2) if (shares > 0 and entry_p > 0) else 0.0

        return {
            **acc,
            "market_value": market_val,
            "total_equity": total_equity,
            "total_pnl": total_pnl,
            "total_return_pct": total_ret_pct,
            "unrealized_pct": unrealized_pct,
        }

    def _build_summary(self, portfolio: Dict[str, Any]) -> Dict[str, Any]:
        rows = [self._compute_account_row(acc) for acc in portfolio["accounts"].values()]
        total_initial = round(sum(r["initial_cash"] for r in rows), 2)
        total_cash = round(sum(r["cash"] for r in rows), 2)
        total_market_value = round(sum(r["market_value"] for r in rows), 2)
        total_equity = round(total_cash + total_market_value, 2)
        total_pnl = round(total_equity - total_initial, 2)
        total_return_pct = round((total_pnl / total_initial) * 100.0, 2) if total_initial > 0 else 0.0
        holding_count = sum(1 for r in rows if r["shares_held"] > 0)

        now = datetime.now()
        last_epoch = float(portfolio.get("last_hourly_epoch", 0.0))
        next_check_in_min = max(0, int((last_epoch + 3600 - time.time()) / 60)) if last_epoch > 0 else 0

        return {
            "version": portfolio.get("version", "2.2"),
            "created_at": portfolio.get("created_at"),
            "data_start_date": portfolio.get("data_start_date", DATA_START_DATE),
            "strategy_params": portfolio.get("strategy_params", {}),
            "summary": {
                "stock_count": len(rows),
                "holding_count": holding_count,
                "total_initial": total_initial,
                "total_cash": total_cash,
                "total_market_value": total_market_value,
                "total_equity": total_equity,
                "total_pnl": total_pnl,
                "total_return_pct": total_return_pct,
                "position_ratio_pct": round((total_market_value / total_equity) * 100.0, 2) if total_equity > 0 else 0.0,
            },
            "accounts": rows,
            "trades": portfolio.get("trades", [])[:100],
            "daily_reports": portfolio.get("daily_reports", [])[:30],
            "scheduler": {
                "active": self._scheduler_thread is not None and self._scheduler_thread.is_alive(),
                "in_trading_hours": _is_a_share_trading_window(now),
                "server_time": now.strftime("%Y-%m-%d %H:%M:%S"),
                "last_hourly_check": portfolio.get("last_hourly_check", ""),
                "last_daily_report_date": portfolio.get("last_daily_report_date", ""),
                "next_check_in_min": next_check_in_min if _is_a_share_trading_window(now) else None,
            },
        }

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            portfolio = self.load_portfolio()
            return self._build_summary(portfolio)

    def run_hourly_check(self, allow_trade: bool = True, verify_today_quote: bool = False) -> Dict[str, Any]:
        """
        Execute one hourly scan across all stocks in the paper portfolio.
        If `verify_today_quote=True`, skips execution when live quote date != today (e.g. statutory holidays).
        """
        with self._lock:
            portfolio = self.load_portfolio()
            params = portfolio.get("strategy_params", {})
            config = self._build_config(params)
            strategy = DualRegimeAdaptiveStrategy(
                fast_ema=config.fast_ema,
                slow_ema=config.slow_ema,
                macd_signal=config.macd_signal,
                sma_trend=config.sma_trend,
                sma_fast=config.sma_fast,
                slope_lookback=config.slope_lookback,
                enable_regime_filter=config.enable_regime_filter,
                enable_oversold_swing=config.enable_oversold_swing,
                lot_size=config.lot_size,
            )
            engine = BacktestEngine(config=config)
            trade_events: List[Dict[str, Any]] = []

            if verify_today_quote:
                today_str = datetime.now().strftime("%Y-%m-%d")
                first_code = next(iter(portfolio["accounts"]), None)
                if first_code:
                    _, q = load_stock_data_with_live(first_code, start_date=DATA_START_DATE)
                    if not q or q.get("date") != today_str:
                        return {
                            "skipped": True,
                            "reason": f"今日 ({today_str}) 非A股交易日或暂未开盘",
                            "portfolio": self._build_summary(portfolio),
                        }

            for code, acc in portfolio["accounts"].items():
                self._evaluate_single_stock(
                    acc=acc,
                    config=config,
                    strategy=strategy,
                    engine=engine,
                    allow_trade=allow_trade,
                    trade_events=trade_events,
                )

            for ev in reversed(trade_events):
                portfolio["trades"].insert(0, ev)
            portfolio["trades"] = portfolio["trades"][:500]
            portfolio["last_hourly_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            portfolio["last_hourly_epoch"] = time.time()

            self.save_portfolio(portfolio)
            return {
                "skipped": False,
                "executed_trades": trade_events,
                "portfolio": self._build_summary(portfolio),
            }

    def format_closing_table_markdown(self, summary_data: Dict[str, Any], report_date: str) -> str:
        """Build a clean Markdown table summarizing every stock after market close."""
        s = summary_data["summary"]
        lines = [
            f"### 📊 日线稳健波段模拟盘闭市汇报（{report_date}）",
            "",
            f"- **总初始本金**: ¥{s['total_initial']:,.2f}（{s['stock_count']} 支 × ¥100,000）",
            f"- **当前总资产**: **¥{s['total_equity']:,.2f}**（持仓 ¥{s['total_market_value']:,.2f} | 现金 ¥{s['total_cash']:,.2f}）",
            f"- **组合总盈亏**: **{'+' if s['total_pnl'] >= 0 else ''}¥{s['total_pnl']:,.2f} ({'+' if s['total_return_pct'] >= 0 else ''}{s['total_return_pct']:.2f}%)**",
            "",
            "| 代码 | 名称 | 最新价 | 今日涨跌 | 策略状态 | 持股数(可卖) | 成本价 | 总资产(¥) | 累计盈亏 |",
            "| :---: | :---: | :---: | :---: | :--- | :---: | :---: | :---: | :---: |",
        ]
        for r in summary_data["accounts"]:
            cost_str = f"¥{r['entry_price']:.2f}" if r["shares_held"] > 0 else "-"
            shares_str = f"{r['shares_held']}({r['shares_available']})" if r["shares_held"] > 0 else "0"
            pct_str = f"{r['pct_change']:+.2f}%"
            pnl_str = f"{r['total_pnl']:+,.2f} ({r['total_return_pct']:+.2f}%)"
            lines.append(
                f"| {r['code']} | {r['name']} | ¥{r['last_price']:.2f} | {pct_str} | {r['signal_status']} | "
                f"{shares_str} | {cost_str} | ¥{r['total_equity']:,.2f} | {pnl_str} |"
            )
        return "\n".join(lines)

    def generate_daily_report(self, send_wechat: bool = True, verify_today_quote: bool = False) -> Dict[str, Any]:
        """Refresh latest quotes (without forcing new trades after close) and generate the daily closing table."""
        res = self.run_hourly_check(allow_trade=False, verify_today_quote=verify_today_quote)
        if res.get("skipped"):
            return res

        with self._lock:
            portfolio = self.load_portfolio()
            summary_data = self._build_summary(portfolio)
            quote_dates = [r.get("quote_date") for r in summary_data["accounts"] if r.get("quote_date")]
            report_date = max(quote_dates) if quote_dates else datetime.now().strftime("%Y-%m-%d")

            md_table = self.format_closing_table_markdown(summary_data, report_date)
            with open(LATEST_REPORT_MD, "w", encoding="utf-8") as f:
                f.write(md_table + "\n")

            report_record = {
                "date": report_date,
                "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "summary": summary_data["summary"],
                "rows": [
                    {
                        "code": r["code"],
                        "name": r["name"],
                        "last_price": r["last_price"],
                        "pct_change": r["pct_change"],
                        "signal_status": r["signal_status"],
                        "shares_held": r["shares_held"],
                        "shares_available": r["shares_available"],
                        "entry_price": r["entry_price"],
                        "cash": r["cash"],
                        "market_value": r["market_value"],
                        "total_equity": r["total_equity"],
                        "total_pnl": r["total_pnl"],
                        "total_return_pct": r["total_return_pct"],
                    }
                    for r in summary_data["accounts"]
                ],
                "markdown": md_table,
            }

            # Replace same-date report if regenerated
            reports = [rp for rp in portfolio.get("daily_reports", []) if rp.get("date") != report_date]
            reports.insert(0, report_record)
            portfolio["daily_reports"] = reports[:90]
            portfolio["last_daily_report_date"] = report_date
            self.save_portfolio(portfolio)

        if send_wechat:
            s = summary_data["summary"]
            title = f"📊 闭市汇报 {report_date}：总资产 ¥{s['total_equity']:,.0f} ({s['total_return_pct']:+.2f}%)"
            send_wechat_message(title, md_table, event_type="DAILY_REPORT")

        return {
            "skipped": False,
            "report": report_record,
            "portfolio": summary_data,
        }

    def _keep_system_awake(self) -> None:
        """Prevent Windows from entering sleep/hibernate while the monitor thread is alive (screen can still turn off)."""
        if sys.platform == "win32":
            try:
                es_continuous = 0x80000000
                es_system_required = 0x00000001
                ctypes.windll.kernel32.SetThreadExecutionState(es_continuous | es_system_required)
            except Exception:
                pass

    def start_scheduler(self) -> None:
        """Start background daemon scheduler for hourly intraday checks & 15:05 closing reports."""
        if self._scheduler_thread is not None and self._scheduler_thread.is_alive():
            return

        def _loop():
            print("[PaperScheduler] Background A-share hourly monitor started (Windows keep-awake enabled).")
            self._keep_system_awake()
            while not self._stop_event.wait(30.0):
                try:
                    self._keep_system_awake()
                    now = datetime.now()
                    today_str = now.strftime("%Y-%m-%d")
                    portfolio = self.load_portfolio()

                    # 1. Hourly check during A-share trading hours
                    if _is_a_share_trading_window(now):
                        last_epoch = float(portfolio.get("last_hourly_epoch", 0.0))
                        last_date = str(portfolio.get("last_hourly_check", ""))[:10]
                        if last_date != today_str or (time.time() - last_epoch) >= 3600:
                            print(f"[PaperScheduler] Running scheduled hourly check at {now.strftime('%H:%M:%S')}...")
                            self.run_hourly_check(allow_trade=True, verify_today_quote=True)

                    # 2. After-close daily closing table report (>= 15:05)
                    elif _is_after_market_close(now):
                        if portfolio.get("last_daily_report_date") != today_str:
                            print(f"[PaperScheduler] Generating daily closing report for {today_str}...")
                            self.generate_daily_report(send_wechat=True, verify_today_quote=True)
                except Exception as e:
                    print(f"[PaperScheduler] Loop error: {e}")

        self._scheduler_thread = threading.Thread(target=_loop, daemon=True, name="PaperTradingScheduler")
        self._scheduler_thread.start()


paper_manager = PaperTradingManager()
