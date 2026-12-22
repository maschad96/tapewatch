"""Custom Textual widgets and interactive modals for Tapewatch."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, OptionList, Static
from textual.widgets.option_list import Option

from tapewatch.classifier import format_count, format_dollars, format_trade_count
from tapewatch.config import parse_ticker_input
from tapewatch.models import (
    DailyOptionsSummary,
    MarketSession,
    OptionChainRow,
    OptionChainSnapshot,
    OptionPrint,
    Sentiment,
    SentimentFilter,
    SharePrint,
    TickerSnapshot,
)

ET = ZoneInfo("America/New_York")


def sentiment_style(s: Sentiment) -> str:
    return {
        Sentiment.STRONG_BULL: "bold #22c55e",
        Sentiment.BULLISH: "#4ade80",
        Sentiment.NEUTRAL: "#94a3b8",
        Sentiment.BEARISH: "#f87171",
        Sentiment.STRONG_BEAR: "bold #ef4444",
    }[s]


def side_style(side_val: str) -> str:
    if side_val in ("AA", "ASK", "UP"):
        return "bold #22c55e"
    if side_val in ("BB", "BID", "DN"):
        return "bold #ef4444"
    return "#94a3b8"


def format_et_time(ts: datetime, include_date: bool = False) -> str:
    local = ts.astimezone(ET)
    if include_date:
        return local.strftime("%m/%d %H:%M")
    return local.strftime("%H:%M:%S")


def render_daily_puts_calls(summary: DailyOptionsSummary) -> Text:
    """Render a compact, high-contrast current-trading-day Puts vs Calls line."""
    day_lbl = summary.trading_day.strftime("%m/%d")
    t = Text()
    if summary.has_current_day_flow:
        put_unit = "trade" if summary.put_trades == 1 else "trades"
        call_unit = "trade" if summary.call_trades == 1 else "trades"
        puts_lead = summary.put_dollars > summary.call_dollars
        calls_lead = summary.call_dollars > summary.put_dollars

        t.append(f"DAY {day_lbl}  ", style="bold #94a3b8")
        t.append("Puts: ", style="bold #e879f9")
        t.append(f"{format_trade_count(summary.put_trades)} {put_unit} ", style="#e2e8f0")
        t.append(
            format_dollars(summary.put_dollars),
            style="bold #f87171" if puts_lead else "bold #e879f9",
        )
        t.append("  vs  ", style="#64748b")
        t.append("Calls: ", style="bold #38bdf8")
        t.append(f"{format_trade_count(summary.call_trades)} {call_unit} ", style="#e2e8f0")
        t.append(
            format_dollars(summary.call_dollars),
            style="bold #22c55e" if calls_lead else "bold #38bdf8",
        )
        return t

    # Pre-market / before options open on current trading day (compact <=72 chars for split pane)
    t.append(f"{day_lbl} PRE ", style="bold #f59e0b")
    t.append("Puts: ", style="#e879f9")
    t.append("0 $0", style="#94a3b8")
    t.append(" vs ", style="#64748b")
    t.append("Calls: ", style="#38bdf8")
    t.append("0 $0", style="#94a3b8")
    if summary.has_prev_day_flow and summary.prev_day is not None:
        prev_lbl = summary.prev_day.strftime("%m/%d")
        t.append(
            f" · {prev_lbl}: P {format_count(summary.prev_put_trades)} "
            f"{format_dollars(summary.prev_put_dollars)} / "
            f"C {format_count(summary.prev_call_trades)} "
            f"{format_dollars(summary.prev_call_dollars)}",
            style="#64748b",
        )
    return t


class HeaderPulseBar(Static):
    """Top trading-desk header with provider status, aggregate bull/bear meter, and ET clock."""

    def render_status(
        self,
        *,
        provider: str,
        ws_live: bool,
        session: MarketSession,
        bull_dollars: float,
        bear_dollars: float,
        sentiment_filter: SentimentFilter,
        active_ticker: str | None,
        paused: bool,
        queued: int,
        last_error: str,
    ) -> None:
        now_et = datetime.now(ET).strftime("%H:%M:%S ET")
        total = bull_dollars + bear_dollars
        bull_pct = (bull_dollars / total * 100.0) if total > 0 else 50.0
        net = bull_dollars - bear_dollars

        bar_len = 14
        filled = round(bar_len * bull_pct / 100.0)
        filled = max(0, min(bar_len, filled))

        t = Text()
        t.append("◆ TAPEWATCH ", style="bold #38bdf8")

        feed_lbl = f"{provider.upper()} WS" if ws_live else f"{provider.upper()} LIVE"
        feed_style = "bold #22c55e" if ws_live else "bold #38bdf8"
        t.append(f"[{feed_lbl}]", style=feed_style)
        t.append(" ")

        sess_color = {
            MarketSession.REGULAR: "bold #22c55e",
            MarketSession.PRE: "bold #f59e0b",
            MarketSession.POST: "bold #f59e0b",
            MarketSession.CLOSED: "bold #94a3b8",
        }[session]
        t.append(f"[{session.value}]", style=sess_color)

        if paused:
            t.append(f"  ⏸ PAUSED ({queued})", style="bold #f59e0b")

        t.append("   Flow: ", style="#94a3b8")
        t.append("█" * filled, style="#22c55e")
        t.append("█" * (bar_len - filled), style="#ef4444")
        t.append(
            f" {bull_pct:4.0f}% BULL",
            style="bold #22c55e"
            if bull_pct >= 52
            else ("bold #ef4444" if bull_pct <= 48 else "#e2e8f0"),
        )
        t.append(
            f" (Net {'+' if net >= 0 else ''}{format_dollars(net)})",
            style="#4ade80" if net >= 0 else "#f87171",
        )

        scope = active_ticker or "ALL"
        t.append(f"   Scope: {scope}", style="bold #38bdf8")
        filter_style = {
            SentimentFilter.ALL: "#cbd5e1",
            SentimentFilter.BULLISH: "bold #22c55e",
            SentimentFilter.BEARISH: "bold #ef4444",
            SentimentFilter.UNUSUAL: "bold #f59e0b",
            SentimentFilter.WHALE: "bold #f59e0b",
        }[sentiment_filter]
        t.append("  Filter: ", style="#94a3b8")
        t.append(sentiment_filter.value, style=filter_style)
        t.append(f"   {now_et}", style="bold #e2e8f0")

        if last_error:
            t.append(f"  ! {last_error[:45]}", style="bold #f59e0b")

        self.update(t)


class TickerChip(Static):
    """Clickable watchlist summary chip showing price, % change, and shares/options bias."""

    class Selected(Message):
        def __init__(self, symbol: str | None) -> None:
            self.symbol = symbol
            super().__init__()

    def __init__(self, symbol: str | None, hotkey: str = "") -> None:
        super().__init__("")
        self.symbol = symbol  # None represents ALL
        self.hotkey = hotkey

    def on_click(self) -> None:
        self.post_message(self.Selected(self.symbol))

    def set_active(self, active: bool) -> None:
        self.set_class(active, "active")

    def refresh_all_chip(self, count: int, bull_d: float, bear_d: float) -> None:
        total = bull_d + bear_d
        bull_pct = (bull_d / total * 100.0) if total > 0 else 50.0
        self.set_class(bull_pct >= 55, "bull")
        self.set_class(bull_pct <= 45, "bear")

        t = Text()
        t.append(f"[{self.hotkey}] ", style="#64748b")
        t.append("ALL", style="bold #f8fafc")
        t.append(f" ({count})\n", style="#94a3b8")
        bias_txt = "▲ BULL" if bull_pct >= 55 else ("▼ BEAR" if bull_pct <= 45 else "· MIXED")
        bias_st = (
            "bold #22c55e" if bull_pct >= 55 else ("bold #ef4444" if bull_pct <= 45 else "#94a3b8")
        )
        t.append(f"{bias_txt} {bull_pct:.0f}%\n", style=bias_st)
        net = bull_d - bear_d
        t.append(
            f"Net {'+' if net >= 0 else ''}{format_dollars(net)}",
            style="#4ade80" if net >= 0 else "#f87171",
        )
        self.update(t)

    def refresh_snapshot(self, snap: TickerSnapshot | None) -> None:
        sym = self.symbol or "?"
        if snap is None or snap.price <= 0:
            t = Text()
            if self.hotkey:
                t.append(f"[{self.hotkey}] ", style="#64748b")
            t.append(f"{sym}\n", style="bold #f8fafc")
            t.append("Loading...", style="#64748b")
            self.update(t)
            return

        overall = snap.overall_sentiment
        self.set_class(overall.is_bullish, "bull")
        self.set_class(overall.is_bearish, "bear")

        t = Text()
        if self.hotkey:
            t.append(f"[{self.hotkey}]", style="#64748b")
        label = f"{sym}*" if snap.is_proxy else sym
        t.append(f"{label:<6}", style="bold #f8fafc")
        sig = "▲" if overall.is_bullish else ("▼" if overall.is_bearish else "·")
        sig_word = "BULL" if overall.is_bullish else ("BEAR" if overall.is_bearish else "MIX")
        t.append(f" {sig}{sig_word}\n", style=sentiment_style(overall))

        px_str = f"{snap.price:,.0f}" if snap.price >= 10000 else f"{snap.price:.2f}"
        chg_style = "#22c55e" if snap.change_pct >= 0 else "#ef4444"
        t.append(f"{px_str} ", style="#e2e8f0")
        t.append(f"{snap.change_pct:+.2f}%\n", style=chg_style)

        sh = snap.shares_sentiment
        op = snap.options_sentiment
        t.append("S:", style="#64748b")
        t.append(
            "▲" if sh.is_bullish else ("▼" if sh.is_bearish else "·"), style=sentiment_style(sh)
        )
        t.append(" O:", style="#64748b")
        t.append(
            "▲" if op.is_bullish else ("▼" if op.is_bearish else "·"), style=sentiment_style(op)
        )
        net = snap.net_flow_dollars
        if abs(net) >= 1000:
            t.append(
                f" {'+' if net >= 0 else ''}{format_dollars(net)}",
                style="#4ade80" if net >= 0 else "#f87171",
            )
        self.update(t)


class SentimentInspector(Static):
    """Bottom inspector explaining the selected print or active ticker's order-flow verdict."""

    def show_share_print(self, pr: SharePrint, snap: TickerSnapshot | None) -> None:
        t = Text()
        t.append("SHARE PRINT  ", style="bold #38bdf8")
        sym_txt = (
            f"{pr.symbol} (via {pr.source_symbol})" if pr.symbol != pr.source_symbol else pr.symbol
        )
        t.append(f"{sym_txt}  ", style="bold #f8fafc")
        t.append(f"{pr.sentiment.short_label}  ", style=sentiment_style(pr.sentiment))
        t.append(
            f"{pr.size:,} sh @ ${pr.price:.2f} ({format_dollars(pr.notional)})  ",
            style="#e2e8f0",
        )
        t.append(f"Side: {pr.side.value}  ", style=side_style(pr.side.value))
        if pr.tags:
            t.append("[" + " ".join(pr.tags) + "] ", style="bold #f59e0b")
        t.append(f"\nWhy: {pr.reason}", style="#cbd5e1")
        if snap and snap.vwap:
            rel = "above" if pr.price >= snap.vwap else "below"
            t.append(
                f"  |  Session VWAP: ${snap.vwap:.2f} ({rel})  |  "
                f"Ticker Shares Bull {format_dollars(snap.share_bull_dollars)} vs "
                f"Bear {format_dollars(snap.share_bear_dollars)}",
                style="#94a3b8",
            )
        self.update(t)

    def show_option_print(self, pr: OptionPrint, snap: TickerSnapshot | None) -> None:
        t = Text()
        t.append("OPTION FLOW  ", style="bold #a855f7")
        sym_txt = (
            f"{pr.symbol} (via {pr.source_symbol})" if pr.symbol != pr.source_symbol else pr.symbol
        )
        t.append(f"{sym_txt} {pr.contract_label} ({pr.dte}DTE)  ", style="bold #f8fafc")
        t.append(f"{pr.sentiment.short_label}  ", style=sentiment_style(pr.sentiment))
        t.append(
            f"{pr.size:,}x @ ${pr.price:.2f} (Prem {format_dollars(pr.premium)})  ",
            style="#e2e8f0",
        )
        t.append(f"Vol {pr.volume:,} / OI {pr.open_interest:,}  ", style="#cbd5e1")
        if pr.implied_volatility:
            t.append(f"IV {pr.implied_volatility * 100:.1f}%  ", style="#94a3b8")
        if pr.tags:
            t.append("[" + " ".join(pr.tags) + "]", style="bold #f59e0b")
        t.append(f"\nWhy: {pr.reason}", style="#cbd5e1")
        if snap:
            if snap.daily_options is not None and snap.daily_options.has_current_day_flow:
                d = snap.daily_options
                day_lbl = d.trading_day.strftime("%m/%d")
                t.append(
                    f"  |  Day {day_lbl}: Puts {format_trade_count(d.put_trades)} "
                    f"{format_dollars(d.put_dollars)} vs "
                    f"Calls {format_trade_count(d.call_trades)} {format_dollars(d.call_dollars)}",
                    style="#94a3b8",
                )
            else:
                calls_d = format_dollars(snap.option_call_dollars)
                puts_d = format_dollars(snap.option_put_dollars)
                t.append(
                    f"  |  Ticker Opts Bull {format_dollars(snap.option_bull_dollars)} vs "
                    f"Bear {format_dollars(snap.option_bear_dollars)}  "
                    f"(Puts {puts_d} / Calls {calls_d})",
                    style="#94a3b8",
                )
        self.update(t)

    def show_ticker_summary(
        self,
        snap: TickerSnapshot | None,
        active_ticker: str | None,
        day_summary: DailyOptionsSummary | None = None,
    ) -> None:
        t = Text()
        if snap is None:
            t.append("WATCHLIST OVERVIEW  ", style="bold #38bdf8")
            if day_summary is not None:
                t.append_text(render_daily_puts_calls(day_summary))
                t.append("\n")
            else:
                t.append(
                    "Select any print in Shares Tape or Options Tape to inspect exact "
                    "bullish/bearish order-flow logic.\n",
                    style="#94a3b8",
                )
            t.append(
                "Select any print to inspect flow logic  ·  [a] Add  [x] Remove  [0-9] Focus  "
                "(* = index spot + liquid ETF proxy tape)",
                style="#64748b",
            )
            self.update(t)
            return

        t.append(f"{snap.symbol} SUMMARY  ", style="bold #38bdf8")
        if snap.is_proxy:
            t.append(f"(Index {snap.spot_symbol} · tape via {snap.tape_symbol})  ", style="#f59e0b")
        t.append(
            f"{snap.overall_sentiment.short_label}  ", style=sentiment_style(snap.overall_sentiment)
        )
        t.append(f"Spot {snap.price:,.2f} ({snap.change_pct:+.2f}%)  ", style="#e2e8f0")
        if snap.vwap:
            t.append(f"VWAP {snap.vwap:.2f}  ", style="#94a3b8")
        if snap.bid and snap.ask:
            t.append(f"NBBO {snap.bid:.2f}x{snap.ask:.2f}", style="#94a3b8")
        sh_bull = format_dollars(snap.share_bull_dollars)
        sh_bear = format_dollars(snap.share_bear_dollars)
        t.append(f"\nShares: Bull {sh_bull} vs Bear {sh_bear}  |  ", style="#cbd5e1")
        active_day = snap.daily_options or day_summary
        if active_day is not None:
            t.append_text(render_daily_puts_calls(active_day))
        else:
            op_bull = format_dollars(snap.option_bull_dollars)
            op_bear = format_dollars(snap.option_bear_dollars)
            t.append(f"Options: Bull {op_bull} vs Bear {op_bear}", style="#cbd5e1")
        if snap.top_bull_contract:
            t.append(f"  |  Top Bull: {snap.top_bull_contract}", style="#22c55e")
        if snap.top_bear_contract:
            t.append(f"  |  Top Bear: {snap.top_bear_contract}", style="#ef4444")
        self.update(t)

    def show_chain_row(
        self,
        chain: OptionChainSnapshot,
        row: OptionChainRow,
        *,
        call_ask_bid: tuple[int, int] | None = None,
        put_ask_bid: tuple[int, int] | None = None,
    ) -> None:
        """Render complete Call + Put Greeks, @Ask/@Bid flow, Vol/OI, and breakevens."""
        st_lbl = f"{row.strike:.0f}" if row.strike.is_integer() else f"{row.strike:.2f}"
        exp_lbl = chain.expiration.strftime("%m/%d")
        t = Text()
        t.append(f"{chain.symbol} {exp_lbl} ${st_lbl}  ", style="bold #38bdf8")

        def _fmt_leg(label: str, leg_style: str, is_call: bool) -> None:
            leg = row.call if is_call else row.put
            ab = call_ask_bid if is_call else put_ask_bid
            t.append(f"{label}: ", style=leg_style)
            if leg is None:
                t.append("—", style="#64748b")
                return
            bid_s = f"{leg.bid:.2f}" if leg.bid is not None else "-"
            ask_s = f"{leg.ask:.2f}" if leg.ask is not None else "-"
            t.append(f"${leg.last:.2f} ", style="bold #f8fafc")
            t.append(f"({bid_s}x{ask_s}) ", style="#94a3b8")
            ask_v = ab[0] if ab is not None else leg.ask_volume
            bid_v = ab[1] if ab is not None else leg.bid_volume
            ask_st = "#22c55e" if is_call else "#ef4444"
            bid_st = "#ef4444" if is_call else "#22c55e"
            t.append(f"@A:{format_count(ask_v)} ", style=ask_st)
            t.append(f"@B:{format_count(bid_v)} ", style=bid_st)
            t.append(
                f"V:{format_count(leg.volume)}/OI:{format_count(leg.open_interest)} ",
                style="bold #f59e0b" if leg.is_unusual else "#cbd5e1",
            )
            t.append(f"{format_dollars(leg.day_premium)} ", style="#e2e8f0")
            if leg.implied_volatility and leg.implied_volatility < 10.0:
                t.append(f"IV:{leg.implied_volatility * 100:.0f}% ", style="#cbd5e1")
            if leg.delta is not None:
                t.append(f"Δ{leg.delta:+.2f} ", style="#38bdf8" if is_call else "#e879f9")
            if leg.gamma is not None:
                t.append(f"Γ{leg.gamma:.3f} ", style="#94a3b8")
            if leg.theta is not None:
                t.append(f"Θ{leg.theta:+.2f} ", style="#f87171")
            mid_px = leg.mid if leg.mid > 0 else leg.last
            if mid_px > 0:
                be = (row.strike + mid_px) if is_call else (row.strike - mid_px)
                t.append(f"BE ${be:.2f}", style="#22c55e" if is_call else "#f87171")

        _fmt_leg("CALL", "bold #38bdf8", True)
        t.append("\n")
        t.append(" " * (len(f"{chain.symbol} {exp_lbl} ${st_lbl}  ")))
        _fmt_leg("PUT ", "bold #e879f9", False)
        self.update(t)

    def show_chain_expiry(
        self,
        *,
        symbol: str,
        expiration: date,
        dte: int,
        expanded: bool,
        loading: bool,
        chain: OptionChainSnapshot | None = None,
        call_ask_bid: tuple[int, int] = (0, 0),
        put_ask_bid: tuple[int, int] = (0, 0),
    ) -> None:
        """Render a 2-line expiration banner summary when an expiry row is highlighted."""
        exp_lbl = expiration.strftime("%m/%d/%y")
        t = Text()
        t.append(f"{symbol} {exp_lbl} ({dte}DTE)  ", style="bold #a855f7")
        if loading:
            t.append("[LOADING...]  ", style="bold #f59e0b")
        elif expanded:
            t.append("[OPEN]  ", style="bold #22c55e")
        else:
            t.append("[COLLAPSED]  ", style="bold #94a3b8")

        if chain is None:
            t.append(
                "\nClick this row or press [Enter]/[Space] to expand & load live strikes  ·  "
                "[+] Expand All  [-] Collapse All  [n] Solo",
                style="#94a3b8",
            )
            self.update(t)
            return

        if chain.expected_move is not None and chain.expected_move_pct is not None:
            t.append("ExpMove ", style="#94a3b8")
            t.append(
                f"±${chain.expected_move:.2f} (±{chain.expected_move_pct:.1f}%)  ",
                style="bold #f59e0b",
            )
        if chain.max_pain is not None:
            mp = chain.max_pain
            mp_s = f"{mp:.0f}" if mp.is_integer() else f"{mp:.1f}"
            t.append("MaxPain ", style="#94a3b8")
            t.append(f"${mp_s}  ", style="bold #facc15")
        if chain.atm_iv is not None:
            t.append(f"ATM IV {chain.atm_iv * 100:.1f}%  ", style="#e2e8f0")
        if chain.call_wall_strike is not None:
            cw_s = (
                f"{chain.call_wall_strike:.0f}"
                if chain.call_wall_strike.is_integer()
                else f"{chain.call_wall_strike:.1f}"
            )
            t.append(f"CW:{cw_s}C ", style="#22c55e")
        if chain.put_wall_strike is not None:
            pw_s = (
                f"{chain.put_wall_strike:.0f}"
                if chain.put_wall_strike.is_integer()
                else f"{chain.put_wall_strike:.1f}"
            )
            t.append(f"PW:{pw_s}P", style="#f43f5e")

        t.append("\nCALLS ", style="bold #38bdf8")
        t.append(f"@A:{format_count(call_ask_bid[0])} ", style="#22c55e")
        t.append(f"@B:{format_count(call_ask_bid[1])} ", style="#ef4444")
        t.append(
            f"V:{format_count(chain.total_call_vol)} OI:{format_count(chain.total_call_oi)} "
            f"{format_dollars(chain.total_call_prem)}  |  ",
            style="#cbd5e1",
        )
        t.append("PUTS ", style="bold #e879f9")
        t.append(f"@A:{format_count(put_ask_bid[0])} ", style="#ef4444")
        t.append(f"@B:{format_count(put_ask_bid[1])} ", style="#22c55e")
        t.append(
            f"V:{format_count(chain.total_put_vol)} OI:{format_count(chain.total_put_oi)} "
            f"{format_dollars(chain.total_put_prem)}  ·  [Enter/Space] Toggle",
            style="#cbd5e1",
        )
        self.update(t)


class ChainDataTable(DataTable[Text]):
    """Options Chain DataTable where single-clicking an expiration banner row toggles it."""

    async def _on_click(self, event: events.Click) -> None:
        meta = event.style.meta
        row_index = meta.get("row")
        clicked_exp_key = None
        if isinstance(row_index, int) and 0 <= row_index < len(self.ordered_rows):
            row_key_obj = self.ordered_rows[row_index].key
            if isinstance(row_key_obj.value, str) and row_key_obj.value.startswith("exp:"):
                clicked_exp_key = row_key_obj

        prev_coord = self.cursor_coordinate
        await super()._on_click(event)
        if (
            clicked_exp_key is not None
            and self.show_cursor
            and self.cursor_type == "row"
            and self.cursor_coordinate != prev_coord
        ):
            self.post_message(DataTable.RowSelected(self, self.cursor_row, clicked_exp_key))


class ExpiryPill(Static):
    """Compact clickable expiration toggle pill inside the Options Chain expiry bar."""

    class Toggled(Message):
        def __init__(self, expiration: date) -> None:
            self.expiration = expiration
            super().__init__()

    def __init__(self, expiration: date, dte: int, today_year: int) -> None:
        super().__init__("")
        self.expiration = expiration
        self.dte = dte
        self.today_year = today_year
        self.set_state(expanded=False, loading=False, active=False)

    def on_click(self) -> None:
        self.post_message(self.Toggled(self.expiration))

    def set_state(self, *, expanded: bool, loading: bool, active: bool = False) -> None:
        self.set_class(expanded, "expanded")
        self.set_class(loading, "loading")
        self.set_class(active, "active")
        icon = "⟳" if loading else ("▼" if expanded else "▸")
        if self.expiration.year == self.today_year or self.dte <= 60:
            date_lbl = f"{self.expiration.strftime('%m/%d')}({self.dte}d)"
        else:
            date_lbl = f"{self.expiration.strftime('%m/%d')}'{self.expiration.strftime('%y')}"
        style = (
            "bold #f59e0b"
            if loading
            else ("bold #f8fafc" if expanded else "#94a3b8")
        )
        self.update(Text(f"{icon}{date_lbl}", style=style))


class ExpiryActionPill(Static):
    """Compact bulk action pill (+All, -None, 1 Solo) in the Options Chain expiry bar."""

    class Triggered(Message):
        def __init__(self, action: Literal["all", "none", "solo"]) -> None:
            self.action = action
            super().__init__()

    def __init__(self, action: Literal["all", "none", "solo"], label: str) -> None:
        super().__init__(label, classes="expiry-action-pill")
        self.action = action

    def on_click(self) -> None:
        self.post_message(self.Triggered(self.action))


class AddTickerModal(ModalScreen[list[str] | None]):
    """Modal dialog to validate and add one or more tickers."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, validator: Callable[[str], Awaitable[tuple[bool, str]]]) -> None:
        super().__init__()
        self._validator = validator

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static("Add Tickers to Watchlist", id="modal-title")
            yield Static(
                "Enter one or more symbols separated by spaces or commas "
                "(e.g. AMD, PLTR, IWM, SPX).",
                id="modal-hint",
            )
            yield Input(placeholder="AMD, PLTR, AAPL", id="ticker-input")
            yield Static("", id="modal-status")
            with Horizontal(id="modal-buttons"):
                yield Button("Cancel", variant="default", id="cancel-btn")
                yield Button("Add", variant="primary", id="submit-btn")

    def on_mount(self) -> None:
        self.query_one("#ticker-input", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel-btn":
            self.dismiss(None)
        elif event.button.id == "submit-btn":
            await self._submit()

    async def on_input_submitted(self, _event: Input.Submitted) -> None:
        await self._submit()

    async def _submit(self) -> None:
        inp = self.query_one("#ticker-input", Input)
        status = self.query_one("#modal-status", Static)
        submit_btn = self.query_one("#submit-btn", Button)
        raw = inp.value
        try:
            symbols = parse_ticker_input(raw)
        except ValueError as exc:
            status.update(Text(str(exc), style="bold #ef4444"))
            return

        submit_btn.disabled = True
        status.update(Text(f"Verifying {', '.join(symbols)} against live feed...", style="#38bdf8"))
        valid: list[str] = []
        errors: list[str] = []
        for sym in symbols:
            ok, msg = await self._validator(sym)
            if ok:
                valid.append(sym)
            else:
                errors.append(msg)

        submit_btn.disabled = False
        if not valid:
            status.update(Text(" | ".join(errors), style="bold #ef4444"))
            return
        self.dismiss(valid)


class RemoveTickerModal(ModalScreen[str | None]):
    """Modal dialog to pick and remove a ticker from the watchlist."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, tickers: list[str], snapshots: dict[str, TickerSnapshot]) -> None:
        super().__init__()
        self._tickers = tickers
        self._snapshots = snapshots

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static("Remove Ticker from Watchlist", id="modal-title")
            yield Static(
                "Select a ticker and press Enter to remove it (changes save immediately).",
                id="modal-hint",
            )
            options: list[Option] = []
            for sym in self._tickers:
                snap = self._snapshots.get(sym)
                if snap and snap.price > 0:
                    label = (
                        f"{sym:<8}  {snap.price:>9,.2f}  {snap.change_pct:+6.2f}%  "
                        f"{snap.overall_sentiment.short_label}"
                    )
                else:
                    label = f"{sym:<8}  (loading)"
                options.append(Option(label, id=sym))
            yield OptionList(*options, id="remove-list")
            with Horizontal(id="modal-buttons"):
                yield Button("Cancel", variant="default", id="cancel-btn")
                yield Button("Remove", variant="error", id="remove-btn")

    def on_mount(self) -> None:
        ol = self.query_one("#remove-list", OptionList)
        ol.focus()
        if self._tickers:
            ol.highlighted = 0

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id:
            self.dismiss(str(event.option.id))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel-btn":
            self.dismiss(None)
        elif event.button.id == "remove-btn":
            ol = self.query_one("#remove-list", OptionList)
            if ol.highlighted is not None and 0 <= ol.highlighted < len(self._tickers):
                self.dismiss(self._tickers[ol.highlighted])


class HelpModal(ModalScreen[None]):
    """Signal classification legend and keyboard shortcuts."""

    BINDINGS = [("escape", "close", "Close"), ("q", "close", "Close"), ("?", "close", "Close")]

    def compose(self) -> ComposeResult:
        legend = Text()
        legend.append("HOW BULLISH VS BEARISH IS IDENTIFIED\n", style="bold #38bdf8")
        legend.append("\nShares Tape (Lee-Ready Order Flow):\n", style="bold #f8fafc")
        legend.append("  • AA / ASK (at or above ask)   -> ", style="#cbd5e1")
        legend.append("▲ BULLISH / ▲▲ STRONG BULL\n", style="bold #22c55e")
        legend.append("  • BB / BID (at or below bid)   -> ", style="#cbd5e1")
        legend.append("▼ BEARISH / ▼▼ STRONG BEAR\n", style="bold #ef4444")
        legend.append("  • Inside spread / 1m bars      -> ", style="#cbd5e1")
        legend.append("Tick rule (UP = Bull, DN = Bear, MID = Neutral)\n", style="#94a3b8")
        legend.append(
            "  • Tags: WHALE (>=$1M), BLOCK (>=$250K / 10K sh), "
            "SWEEP (through NBBO), WS (live tick)\n",
            style="#f59e0b",
        )
        legend.append("\nOptions Tape (Quote Rule x Call/Put):\n", style="bold #f8fafc")
        legend.append("  • CALL bought at/above ASK     -> ", style="#cbd5e1")
        legend.append("▲ BULLISH\n", style="bold #22c55e")
        legend.append("  • PUT  sold   at/below BID     -> ", style="#cbd5e1")
        legend.append("▲ BULLISH (short put floor)\n", style="bold #22c55e")
        legend.append("  • PUT  bought at/above ASK     -> ", style="#cbd5e1")
        legend.append("▼ BEARISH\n", style="bold #ef4444")
        legend.append("  • CALL sold   at/below BID     -> ", style="#cbd5e1")
        legend.append("▼ BEARISH (call overwrite)\n", style="bold #ef4444")
        legend.append("  • Crossed at MID               -> ", style="#cbd5e1")
        legend.append("· NEUTRAL\n", style="#94a3b8")
        legend.append(
            "  • Tags: WHALE (>=$250K prem), SWEEP (>=$50K through NBBO), "
            "UNUS (Vol > 1.25x OI), 0DTE\n"
            "  • Day Puts vs Calls bar: Strictly tracks the current ET trading day's total\n"
            "    put vs call dollar notional and observed trades across near-term expirations\n"
            "    (resets automatically each trading day; shows prior session dimmed pre-market).\n",
            style="#f59e0b",
        )
        legend.append("\nIndex Mapping:\n", style="bold #f8fafc")
        legend.append(
            "  • DJI shows live ^DJI spot and routes shares/options tape via DIA (DJI*).\n"
            "  • SPX -> ^GSPC/SPY, NDX -> ^NDX/QQQ, RUT -> ^RUT/IWM, VIX -> ^VIX/VIXY.\n",
            style="#94a3b8",
        )
        legend.append("\nKeyboard Shortcuts:\n", style="bold #38bdf8")
        legend.append(
            "  a      Add ticker(s)        x / d  Remove ticker\n"
            "  f      Cycle filter         w      Toggle WHALE-only filter\n"
            "  c      Live Options Chain   Enter/Space  Expand/Collapse expiry\n"
            "  + / -  Expand/Collapse ALL  n      Solo one expiry  ,/. Step exp\n"
            "  m      Chain strikes ±15/30 0      Show ALL tickers\n"
            "  1-9    Focus ticker #1-9    [ / ]  Prev / Next ticker\n"
            "  s / o  Zoom Shares/Options  p      Pause / Resume tape\n"
            "  t/Home Jump to live top     e/End  Jump to start of day\n"
            "  r      Reconcile full day   q      Quit cleanly\n",
            style="#e2e8f0",
        )

        with Vertical(id="modal-box", classes="wide"):
            yield Static("Tapewatch · Order-Flow Legend & Shortcuts", id="modal-title")
            with VerticalScroll(id="help-body"):
                yield Static(legend)
            with Horizontal(id="modal-buttons"):
                yield Button("Close", variant="primary", id="close-btn")

    def action_close(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, _event: Button.Pressed) -> None:
        self.dismiss(None)
