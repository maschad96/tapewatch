"""Custom Textual widgets and interactive modals for Tapewatch."""

from __future__ import annotations

from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import date, datetime
from time import monotonic
from typing import Literal
from zoneinfo import ZoneInfo

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.geometry import Size
from textual.message import Message
from textual.screen import ModalScreen
from textual.strip import Strip
from textual.widgets import Button, DataTable, Input, OptionList, Static
from textual.widgets.data_table import RowKey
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
from tapewatch.themes import PALETTES, palette

ET = ZoneInfo("America/New_York")


def sentiment_style(s: Sentiment) -> str:
    p = palette()
    return {
        Sentiment.STRONG_BULL: f"bold {p.up}",
        Sentiment.BULLISH: p.up,
        Sentiment.NEUTRAL: p.muted,
        Sentiment.BEARISH: p.down,
        Sentiment.STRONG_BEAR: f"bold {p.down}",
    }[s]


def side_style(side_val: str) -> str:
    p = palette()
    if side_val in ("AA", "ASK", "UP"):
        return f"bold {p.up}"
    if side_val in ("BB", "BID", "DN"):
        return f"bold {p.down}"
    return p.muted


def format_et_time(ts: datetime, include_date: bool = False) -> str:
    local = ts.astimezone(ET)
    if include_date:
        return local.strftime("%m/%d %H:%M")
    return local.strftime("%H:%M:%S")


def render_daily_puts_calls(summary: DailyOptionsSummary) -> Text:
    """Render a compact, high-contrast current-trading-day Puts vs Calls line."""
    p = palette()
    day_lbl = summary.trading_day.strftime("%m/%d")
    t = Text()
    if summary.has_current_day_flow:
        unit = "update" if summary.estimated else "trade"
        put_unit = unit if summary.put_trades == 1 else unit + "s"
        call_unit = unit if summary.call_trades == 1 else unit + "s"
        puts_lead = summary.put_dollars > summary.call_dollars
        calls_lead = summary.call_dollars > summary.put_dollars

        t.append(f"DAY {day_lbl} {'EST ' if summary.estimated else ''} ", style=f"bold {p.muted}")
        t.append("Puts: ", style=f"bold {p.put}")
        t.append(f"{format_trade_count(summary.put_trades)} {put_unit} ", style=p.text)
        t.append(
            format_dollars(summary.put_dollars),
            style=f"bold {p.down}" if puts_lead else f"bold {p.put}",
        )
        t.append("  vs  ", style=p.dim)
        t.append("Calls: ", style=f"bold {p.accent}")
        t.append(f"{format_trade_count(summary.call_trades)} {call_unit} ", style=p.text)
        t.append(
            format_dollars(summary.call_dollars),
            style=f"bold {p.up}" if calls_lead else f"bold {p.accent}",
        )
        return t

    # Pre-market / before options open on current trading day (compact <=72 chars for split pane)
    t.append(f"{day_lbl} PRE ", style=f"bold {p.accent}")
    t.append("Puts: ", style=p.put)
    t.append("0 $0", style=p.muted)
    t.append(" vs ", style=p.dim)
    t.append("Calls: ", style=p.accent)
    t.append("0 $0", style=p.muted)
    if summary.has_prev_day_flow and summary.prev_day is not None:
        prev_lbl = summary.prev_day.strftime("%m/%d")
        t.append(
            f" · {prev_lbl}: P {format_count(summary.prev_put_trades)} "
            f"{format_dollars(summary.prev_put_dollars)} / "
            f"C {format_count(summary.prev_call_trades)} "
            f"{format_dollars(summary.prev_call_dollars)}",
            style=p.dim,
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
        unread: int = 0,
    ) -> None:
        p = palette()
        now_et = datetime.now(ET).strftime("%H:%M:%S ET")
        total = bull_dollars + bear_dollars
        bull_pct = (bull_dollars / total * 100.0) if total > 0 else 50.0
        net = bull_dollars - bear_dollars

        bar_len = 14
        filled = round(bar_len * bull_pct / 100.0)
        filled = max(0, min(bar_len, filled))

        t = Text()
        t.append("◆ TAPEWATCH ", style=f"bold {p.accent}")

        feed_lbl = f"{provider.upper()} WS" if ws_live else provider.upper()
        feed_style = f"bold {p.up}" if ws_live else f"bold {p.accent}"
        t.append(f"[{feed_lbl}]", style=feed_style)
        t.append(" ")

        sess_color = {
            MarketSession.REGULAR: f"bold {p.up}",
            MarketSession.PRE: f"bold {p.accent}",
            MarketSession.POST: f"bold {p.accent}",
            MarketSession.CLOSED: f"bold {p.muted}",
        }[session]
        t.append(f"[{session.value}]", style=sess_color)

        if unread:
            t.append(f"  b {unread} new", style=f"bold {p.hot}")
        if paused:
            t.append(f"  ⏸ PAUSED ({queued})", style=f"bold {p.accent}")

        width = self.content_size.width
        if width >= 114 + (12 if unread else 0) and not last_error:
            t.append("   Flow  ", style=p.muted)
            if total:
                t.append("█" * filled, style=p.up)
                t.append("█" * (bar_len - filled), style=p.down)
                t.append(
                    f" {bull_pct:4.0f}% BULL",
                    style=f"bold {p.up}"
                    if bull_pct >= 52
                    else (f"bold {p.down}" if bull_pct <= 48 else p.text),
                )
                t.append(
                    f"  Net {'+' if net >= 0 else ''}{format_dollars(net)}",
                    style=p.up if net >= 0 else p.down,
                )
            else:
                t.append("Awaiting activity", style=p.dim)

        scope = active_ticker or "ALL"
        t.append(f"   Scope: {scope}", style=f"bold {p.accent}")
        filter_style = {
            SentimentFilter.ALL: p.text,
            SentimentFilter.BULLISH: f"bold {p.up}",
            SentimentFilter.BEARISH: f"bold {p.down}",
            SentimentFilter.UNUSUAL: f"bold {p.hot}",
            SentimentFilter.WHALE: f"bold {p.hot}",
        }[sentiment_filter]
        t.append("  Filter: ", style=p.muted)
        t.append(sentiment_filter.value, style=filter_style)
        if last_error:
            t.append(f"  ! {last_error[:45]}", style=f"bold {p.down}")
        if width >= t.cell_len + len(now_et) + 2:
            t.append(now_et.rjust(width - t.cell_len), style=f"bold {p.text}")

        self.update(t)


def sparkline(prices: Sequence[float], width: int = 17) -> str:
    """Plot the most recent prices, oldest on the left, without inventing samples."""
    if width <= 0:
        return ""
    samples = prices[-width:]
    if not samples:
        return ""
    low, high = min(samples), max(samples)
    if high == low:
        return "▄" * len(samples)
    return "".join("▁▂▃▄▅▆▇█"[round((v - low) / (high - low) * 7)] for v in samples)


def premium_bar(value: float, maximum: float, width: int = 8) -> str:
    """Linear scale with eighth-cell resolution and a visible minimum for nonzero flow."""
    if min(value, maximum, width) <= 0:
        return ""
    units = max(1, round(min(value / maximum, 1) * width * 8))
    whole, part = divmod(units, 8)
    return "█" * whole + " ▏▎▍▌▋▊▉"[part].strip()


class TickerChip(Static):
    """Three lines of data under a clickable, numbered border title."""

    class Selected(Message):
        def __init__(self, symbol: str | None) -> None:
            self.symbol = symbol
            super().__init__()

    def __init__(self, symbol: str | None, hotkey: str = "") -> None:
        super().__init__("")
        self.symbol = symbol
        self.hotkey = hotkey
        self._current_title = ""
        self.inner_width = 17
        self._quotes: deque[float] = deque(maxlen=17)
        self._last_quote: tuple[datetime, float] | None = None

    def on_click(self) -> None:
        self.post_message(self.Selected(self.symbol))

    def set_active(self, active: bool) -> None:
        self.set_class(active, "active")

    def _title(self, label: str) -> None:
        key = f"\\[{self.hotkey}] " if self.hotkey else ""
        title = key + label
        if self._current_title != title:
            self.border_title = title
            self._current_title = title

    def refresh_all_chip(self, count: int, bull_d: float, bear_d: float) -> None:
        p = palette()
        self._title(f"ALL · {count}")
        total = bull_d + bear_d
        net = bull_d - bear_d
        t = Text(no_wrap=True)
        if total:
            pct = bull_d / total
            filled = round(self.inner_width * pct)
            t.append(f"▲ {pct:>4.0%}", style=p.up)
            t.append(f"▼ {1 - pct:>4.0%}".rjust(self.inner_width - 6) + "\n", style=p.down)
            t.append("━" * filled, style=p.up)
            t.append("━" * (self.inner_width - filled), style=p.down)
        else:
            t.append("Awaiting flow\n" + "─" * self.inner_width, style=p.dim)
        t.append("\nNET", style=p.muted)
        t.append(
            f"{'+' if net > 0 else ''}{format_dollars(net)}".rjust(self.inner_width - 3),
            style=p.up if net > 0 else p.down if net < 0 else p.text,
        )
        self.update(t)

    def refresh_snapshot(
        self, snap: TickerSnapshot | None, shares: Sequence[SharePrint] = ()
    ) -> None:
        p = palette()
        label = (self.symbol or "?") + ("*" if snap and snap.is_proxy else "")
        self._title(label + (" ≠" if snap and snap.divergent else ""))
        if snap is None or snap.price <= 0:
            self.update(Text("Awaiting quote", style=p.dim))
            return

        # Never combine an index quote with its ETF proxy's trade prices.
        quote = (snap.updated_at, snap.price)
        if quote != self._last_quote:
            if (
                self._last_quote
                and self._last_quote[0].astimezone(ET).date()
                != snap.updated_at.astimezone(ET).date()
            ):
                self._quotes.clear()
            self._quotes.append(snap.price)
            self._last_quote = quote
        prices = [pr.price for pr in reversed(shares[:17]) if pr.source_symbol == snap.symbol]
        if snap.is_proxy or len(prices) < 2:
            prices = list(self._quotes)
        elif snap.updated_at >= shares[0].timestamp and prices[-1] != snap.price:
            prices.append(snap.price)

        t = Text(no_wrap=True)
        price = f"{snap.price:,.0f}" if snap.price >= 10000 else f"{snap.price:.2f}"
        t.append(price, style=f"bold {p.ink}")
        change = p.up if snap.change_pct > 0 else p.down if snap.change_pct < 0 else p.muted
        t.append(
            f"{snap.change_pct:+.2f}%".rjust(self.inner_width - len(price)) + "\n", style=change
        )
        trend = p.up if prices[-1] > prices[0] else p.down if prices[-1] < prices[0] else p.muted
        t.append(sparkline(prices, self.inner_width).rjust(self.inner_width) + "\n", style=trend)
        for label, bias in (("S", snap.shares_sentiment), (" O", snap.options_sentiment)):
            t.append(label, style=p.muted)
            t.append(bias.short_label[0], style=sentiment_style(bias))
        net = snap.net_flow_dollars
        t.append(
            f"{'+' if net > 0 else ''}{format_dollars(net)}".rjust(self.inner_width - 5),
            style=p.up if net > 0 else p.down if net < 0 else p.muted,
        )
        self.update(t)


class TapeDataTable(DataTable[Text]):
    """Transient and inspected backgrounds follow print IDs across prepends."""

    def __init__(self, id: str) -> None:
        super().__init__(
            id=id,
            cursor_type="row",
            zebra_stripes=True,
            cell_padding=0,
            cursor_foreground_priority="renderable",
        )
        self.inspected: str | None = None
        self.arrivals: dict[str, float] = {}

    def _update_dimensions(self, new_rows: Iterable[RowKey]) -> None:
        super()._update_dimensions(new_rows)
        self._fit_columns()

    def on_resize(self) -> None:
        self._fit_columns()

    def _fit_columns(self) -> None:
        """Distribute surplus cells between measured columns, preserving full numbers."""
        if not self.size.width or not self.columns:
            return
        cols = self.ordered_columns
        widths = [max(c.content_width, 9 if c.key.value == "Flow" else 0) for c in cols]
        spare = max(0, self.size.width - 1 - sum(widths))
        gap, extra = divmod(spare, len(cols))
        for i, column in enumerate(cols):
            column.auto_width = False
            column.width = widths[i] + gap + (i < extra)
        self.virtual_size = Size(sum(widths) + spare, self.virtual_size.height)

    def inspect_print(self, key: str | None) -> None:
        if key != self.inspected:
            self.inspected = key
            self.refresh()

    def flag_arrivals(self, prints: Sequence[SharePrint | OptionPrint]) -> None:
        until = monotonic() + 0.55
        self.arrivals.update((item.id, until) for item in prints if item.is_live)

    def expire_arrivals(self) -> None:
        if self.arrivals:
            now = monotonic()
            remaining = {k: end for k, end in self.arrivals.items() if end > now}
            if len(remaining) < len(self.arrivals):
                self.arrivals = remaining
                self.refresh()

    def render_line(self, y: int) -> Strip:
        line = super().render_line(y)
        # Tape rows and the fixed header are always one terminal cell high.
        row = self.scroll_offset.y + y - 1
        if y == 0 or row >= self.row_count or not (self.inspected or self.arrivals):
            return line
        key = self.ordered_rows[row].key.value
        if key and key == self.inspected:
            bg = palette().selection
        elif key and self.arrivals.get(key, 0) > monotonic():
            bg = palette().flash
        else:
            return line
        return Strip(Segment.apply_style(line, post_style=Style(bgcolor=bg)), line.cell_length)


class ShortcutBar(Static):
    """Only show complete shortcut labels that fit the terminal."""

    chain = False
    paused = False
    sidebar = False

    def render(self) -> Text:
        p = palette()
        shortcuts = (
            [
                ("c", "Tapes", "toggle_chain"),
                ("Space", "Fold", "toggle_chain_expiry"),
                ("g", "GEX", "gamma"),
                ("k", "Heat", "strike_heatmap"),
                ("h", "Hot", "hot_contracts"),
                ("b", "Alerts", "smart_alerts"),
                ("+", "All", "chain_expand_all"),
                ("-", "None", "chain_collapse_all"),
                ("n", "Solo", "chain_solo_expiry"),
                ("m", "Strikes", "cycle_chain_strikes"),
                ("s", "Calls", "zoom_shares"),
                ("o", "Puts", "zoom_options"),
                (",", "Prev", "prev_expiration"),
                (".", "Next", "next_expiration"),
                ("r", "Refresh", "force_refresh"),
            ]
            if self.chain
            else [
                ("c", "Chain", "toggle_chain"),
                ("h", "Hot", "hot_contracts"),
                ("b", "Alerts", "smart_alerts"),
                ("p", "Resume" if self.paused else "Pause", "toggle_pause"),
                ("i", "Filters", "custom_filters"),
                ("j", "Scans", "saved_scanners"),
                ("g", "GEX", "gamma"),
                ("v", "Flow", "flow_chart"),
                ("k", "Heat", "strike_heatmap"),
                ("z", "Replay", "replay"),
                ("f", "Signal", "cycle_filter"),
                ("w", "Whales", "toggle_whale_filter"),
                ("s", "Shares", "zoom_shares"),
                ("o", "Options", "zoom_options"),
                ("a", "Add", "add_ticker"),
                ("x", "Remove", "remove_ticker"),
                ("t", "Top", "scroll_top"),
                ("e", "Oldest", "scroll_oldest"),
                ("r", "Refresh", "force_refresh"),
            ]
        )
        common = [
            ("l", "Strip" if self.sidebar else "Sidebar", "toggle_sidebar"),
            ("y", "Theme", "select_theme"),
            ("?", "Help", "show_help"),
            ("q", "Quit", "quit"),
        ]

        def length(item: tuple[str, str, str]) -> int:
            return len(item[0]) + len(item[1]) + 3

        width = self.size.width
        while len(shortcuts) > 1 and sum(map(length, shortcuts + common)) > width:
            shortcuts.pop()
        t = Text(no_wrap=True)
        for key, label, action in shortcuts + common:
            start = len(t)
            t.append(f" {key} ", style=f"bold {p.accent} on {p.selection}")
            t.append(f"{label} ", style=p.text)
            t.stylize(Style.from_meta({"@click": f"app.{action}"}), start)
        if len(t) + len(p.name) + 3 <= width:
            t.append(p.name.rjust(width - len(t) - 1), style=p.muted)
        return t


class ThemeModal(ModalScreen[str | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box", classes="themes"):
            yield Static("Terminal theme", id="modal-title")
            items = []
            for key, colors in PALETTES.items():
                t = Text(f"  {colors.name:<20}")
                for color in (colors.accent, colors.up, colors.down, colors.hot):
                    t.append(" ▰ ", style=f"{color} on {colors.surface}")
                items.append(Option(t, id=key))
            yield OptionList(*items, id="themes-list")
            yield Static("↑ ↓ Select    Enter Apply    Esc Cancel", id="modal-hint")

    def on_mount(self) -> None:
        options = self.query_one(OptionList)
        if self.app.theme in PALETTES:
            options.highlighted = list(PALETTES).index(self.app.theme)
        options.focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)


class SentimentInspector(Static):
    """Bottom inspector explaining the selected print or active ticker's order-flow verdict."""

    def show_share_print(self, pr: SharePrint, snap: TickerSnapshot | None) -> None:
        p = palette()
        t = Text()
        t.append(f"SHARES · {pr.activity.description}  ", style=f"bold {p.accent}")
        sym_txt = (
            f"{pr.symbol} (via {pr.source_symbol})" if pr.symbol != pr.source_symbol else pr.symbol
        )
        t.append(f"{sym_txt}  ", style=f"bold {p.ink}")
        t.append(f"{pr.sentiment.short_label}  ", style=sentiment_style(pr.sentiment))
        t.append(
            f"{pr.size:,} sh @ ${pr.price:.2f} ({format_dollars(pr.notional)})  ",
            style=p.text,
        )
        t.append(f"Side: {pr.side.value}  ", style=side_style(pr.side.value))
        if pr.tags:
            t.append(
                "[" + " ".join(pr.tags) + "] ", style=f"bold {p.hot}" if pr.is_unusual else p.muted
            )
        t.append(f"\n{format_et_time(pr.timestamp, include_date=True)} ET  ", style=p.muted)
        t.append(pr.reason, style=p.text)
        if snap and snap.vwap:
            rel = "above" if pr.price >= snap.vwap else "below"
            t.append(
                f"  |  Session VWAP: ${snap.vwap:.2f} ({rel})  |  "
                f"Ticker Shares Bull {format_dollars(snap.share_bull_dollars)} vs "
                f"Bear {format_dollars(snap.share_bear_dollars)}",
                style=p.muted,
            )
        self.update(t)

    def show_option_print(self, pr: OptionPrint, snap: TickerSnapshot | None) -> None:
        p = palette()
        t = Text()
        t.append(f"OPTIONS · {pr.activity.description}  ", style=f"bold {p.put}")
        sym_txt = (
            f"{pr.symbol} (via {pr.source_symbol})" if pr.symbol != pr.source_symbol else pr.symbol
        )
        t.append(f"{sym_txt} {pr.contract_label} ({pr.dte}DTE)  ", style=f"bold {p.ink}")
        t.append(f"{pr.sentiment.short_label}  ", style=sentiment_style(pr.sentiment))
        t.append(
            f"{pr.size:,}x @ ${pr.price:.2f} (Prem {format_dollars(pr.premium)})  ",
            style=p.text,
        )
        t.append(f"Vol {pr.volume:,} / OI {pr.open_interest:,}  ", style=p.text)
        if pr.implied_volatility:
            t.append(f"IV {pr.implied_volatility * 100:.1f}%  ", style=p.muted)
        if pr.tags:
            t.append(
                "[" + " ".join(pr.tags) + "]", style=f"bold {p.hot}" if pr.is_unusual else p.muted
            )
        t.append(f"\n{format_et_time(pr.timestamp, include_date=True)} ET  ", style=p.muted)
        t.append(pr.reason, style=p.text)
        if snap:
            if snap.daily_options is not None and snap.daily_options.has_current_day_flow:
                d = snap.daily_options
                day_lbl = d.trading_day.strftime("%m/%d")
                t.append(
                    f"  |  Day {day_lbl}: Puts {format_trade_count(d.put_trades)} "
                    f"{format_dollars(d.put_dollars)} vs "
                    f"Calls {format_trade_count(d.call_trades)} {format_dollars(d.call_dollars)}",
                    style=p.muted,
                )
            else:
                calls_d = format_dollars(snap.option_call_dollars)
                puts_d = format_dollars(snap.option_put_dollars)
                t.append(
                    f"  |  Ticker Opts Bull {format_dollars(snap.option_bull_dollars)} vs "
                    f"Bear {format_dollars(snap.option_bear_dollars)}  "
                    f"(Puts {puts_d} / Calls {calls_d})",
                    style=p.muted,
                )
        self.update(t)

    def show_ticker_summary(
        self,
        snap: TickerSnapshot | None,
        active_ticker: str | None,
        day_summary: DailyOptionsSummary | None = None,
    ) -> None:
        p = palette()
        t = Text()
        if snap is None:
            t.append("WATCHLIST OVERVIEW  ", style=f"bold {p.accent}")
            if day_summary is not None:
                t.append_text(render_daily_puts_calls(day_summary))
                t.append("\n")
            else:
                t.append(
                    "Select any print in Shares Tape or Options Tape to inspect exact "
                    "bullish/bearish order-flow logic.\n",
                    style=p.muted,
                )
            t.append(
                "Select a row to inspect  ·  [0–9] Focus  ·  S Shares  O Options  "
                "·  Flow bars compare loaded premiums  ·  * ETF proxy tape",
                style=p.dim,
            )
            self.update(t)
            return

        t.append(f"{snap.symbol} SUMMARY  ", style=f"bold {p.accent}")
        if snap.is_proxy:
            t.append(f"(Index {snap.spot_symbol} · tape via {snap.tape_symbol})  ", style=p.accent)
        t.append(
            f"{snap.overall_sentiment.short_label}  ", style=sentiment_style(snap.overall_sentiment)
        )
        t.append(f"Spot {snap.price:,.2f} ({snap.change_pct:+.2f}%)  ", style=p.text)
        if snap.vwap:
            t.append(f"VWAP {snap.vwap:.2f}  ", style=p.muted)
        if snap.bid and snap.ask:
            t.append(f"NBBO {snap.bid:.2f}x{snap.ask:.2f}", style=p.muted)
        sh_bull = format_dollars(snap.share_bull_dollars)
        sh_bear = format_dollars(snap.share_bear_dollars)
        t.append(f"\nShares: Bull {sh_bull} vs Bear {sh_bear}  |  ", style=p.text)
        active_day = snap.daily_options or day_summary
        if active_day is not None:
            t.append_text(render_daily_puts_calls(active_day))
        else:
            op_bull = format_dollars(snap.option_bull_dollars)
            op_bear = format_dollars(snap.option_bear_dollars)
            t.append(f"Options: Bull {op_bull} vs Bear {op_bear}", style=p.text)
        if snap.top_bull_contract:
            t.append(f"  |  Top Bull: {snap.top_bull_contract}", style=p.up)
        if snap.top_bear_contract:
            t.append(f"  |  Top Bear: {snap.top_bear_contract}", style=p.down)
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
        p = palette()
        st_lbl = f"{row.strike:.0f}" if row.strike.is_integer() else f"{row.strike:.2f}"
        exp_lbl = chain.expiration.strftime("%m/%d")
        t = Text()
        t.append(f"{chain.symbol} {exp_lbl} ${st_lbl}  ", style=f"bold {p.accent}")

        def _fmt_leg(label: str, leg_style: str, is_call: bool) -> None:
            leg = row.call if is_call else row.put
            ab = call_ask_bid if is_call else put_ask_bid
            t.append(f"{label}: ", style=leg_style)
            if leg is None:
                t.append("—", style=p.dim)
                return
            bid_s = f"{leg.bid:.2f}" if leg.bid is not None else "-"
            ask_s = f"{leg.ask:.2f}" if leg.ask is not None else "-"
            t.append(f"${leg.last:.2f} ", style=f"bold {p.ink}")
            t.append(f"({bid_s}x{ask_s}) ", style=p.muted)
            ask_v = ab[0] if ab is not None else leg.ask_volume
            bid_v = ab[1] if ab is not None else leg.bid_volume
            ask_st = p.up if is_call else p.down
            bid_st = p.down if is_call else p.up
            t.append(f"@A:{format_count(ask_v)} ", style=ask_st)
            t.append(f"@B:{format_count(bid_v)} ", style=bid_st)
            t.append(
                f"V:{format_count(leg.volume)}/OI:{format_count(leg.open_interest)} ",
                style=f"bold {p.hot}" if leg.is_unusual else p.text,
            )
            t.append(f"{format_dollars(leg.day_premium)} ", style=p.text)
            if leg.implied_volatility and leg.implied_volatility < 10.0:
                t.append(f"IV:{leg.implied_volatility * 100:.0f}% ", style=p.text)
            if leg.delta is not None:
                t.append(f"Δ{leg.delta:+.2f} ", style=p.accent if is_call else p.put)
            if leg.gamma is not None:
                t.append(f"Γ{leg.gamma:.3f} ", style=p.muted)
            if leg.theta is not None:
                t.append(f"Θ{leg.theta:+.2f} ", style=p.down)
            mid_px = leg.mid if leg.mid > 0 else leg.last
            if mid_px > 0:
                be = (row.strike + mid_px) if is_call else (row.strike - mid_px)
                t.append(f"BE ${be:.2f}", style=p.up if is_call else p.down)

        _fmt_leg("CALL", f"bold {p.accent}", True)
        t.append("\n")
        indent = len(f"{chain.symbol} {exp_lbl} ${st_lbl}  ")
        t.append("Enter history ".ljust(indent), style=p.accent)
        _fmt_leg("PUT ", f"bold {p.put}", False)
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
        p = palette()
        exp_lbl = expiration.strftime("%m/%d/%y")
        t = Text()
        t.append(f"{symbol} {exp_lbl} ({dte}DTE)  ", style=f"bold {p.put}")
        if loading:
            t.append("[LOADING...]  ", style=f"bold {p.accent}")
        elif expanded:
            t.append("[OPEN]  ", style=f"bold {p.up}")
        else:
            t.append("[COLLAPSED]  ", style=f"bold {p.muted}")

        if chain is None:
            t.append(
                "\nClick this row or press [Enter]/[Space] to expand & load live strikes  ·  "
                "[+] Expand All  [-] Collapse All  [n] Solo",
                style=p.muted,
            )
            self.update(t)
            return

        if chain.expected_move is not None and chain.expected_move_pct is not None:
            t.append("ExpMove ", style=p.muted)
            t.append(
                f"±${chain.expected_move:.2f} (±{chain.expected_move_pct:.1f}%)  ",
                style=f"bold {p.accent}",
            )
        if chain.max_pain is not None:
            mp = chain.max_pain
            mp_s = f"{mp:.0f}" if mp.is_integer() else f"{mp:.1f}"
            t.append("MaxPain ", style=p.muted)
            t.append(f"${mp_s}  ", style=f"bold {p.ink}")
        if chain.atm_iv is not None:
            t.append(f"ATM IV {chain.atm_iv * 100:.1f}%  ", style=p.text)
        if chain.call_wall_strike is not None:
            cw_s = (
                f"{chain.call_wall_strike:.0f}"
                if chain.call_wall_strike.is_integer()
                else f"{chain.call_wall_strike:.1f}"
            )
            t.append(f"CW:{cw_s}C ", style=p.up)
        if chain.put_wall_strike is not None:
            pw_s = (
                f"{chain.put_wall_strike:.0f}"
                if chain.put_wall_strike.is_integer()
                else f"{chain.put_wall_strike:.1f}"
            )
            t.append(f"PW:{pw_s}P", style=p.down)

        t.append("\nCALLS ", style=f"bold {p.accent}")
        t.append(f"@A:{format_count(call_ask_bid[0])} ", style=p.up)
        t.append(f"@B:{format_count(call_ask_bid[1])} ", style=p.down)
        t.append(
            f"V:{format_count(chain.total_call_vol)} OI:{format_count(chain.total_call_oi)} "
            f"{format_dollars(chain.total_call_prem)}  |  ",
            style=p.text,
        )
        t.append("PUTS ", style=f"bold {p.put}")
        t.append(f"@A:{format_count(put_ask_bid[0])} ", style=p.down)
        t.append(f"@B:{format_count(put_ask_bid[1])} ", style=p.up)
        t.append(
            f"V:{format_count(chain.total_put_vol)} OI:{format_count(chain.total_put_oi)} "
            f"{format_dollars(chain.total_put_prem)}  ·  [Enter/Space] Toggle",
            style=p.text,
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
        # Textual otherwise dispatches to DataTable again after this handler.
        event.prevent_default()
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
        p = palette()
        self.set_class(expanded, "expanded")
        self.set_class(loading, "loading")
        self.set_class(active, "active")
        icon = "⟳" if loading else ("▼" if expanded else "▸")
        if self.expiration.year == self.today_year or self.dte <= 60:
            date_lbl = f"{self.expiration.strftime('%m/%d')}({self.dte}d)"
        else:
            date_lbl = f"{self.expiration.strftime('%m/%d')}'{self.expiration.strftime('%y')}"
        style = f"bold {p.accent}" if loading else (f"bold {p.ink}" if expanded else p.muted)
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
        p = palette()
        inp = self.query_one("#ticker-input", Input)
        status = self.query_one("#modal-status", Static)
        submit_btn = self.query_one("#submit-btn", Button)
        raw = inp.value
        try:
            symbols = parse_ticker_input(raw)
        except ValueError as exc:
            status.update(Text(str(exc), style=f"bold {p.down}"))
            return

        submit_btn.disabled = True
        status.update(Text(f"Verifying {', '.join(symbols)} against live feed...", style=p.accent))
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
            status.update(Text(" | ".join(errors), style=f"bold {p.down}"))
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

    AUTO_FOCUS = "#help-body"
    BINDINGS = [("escape", "close", "Close"), ("q", "close", "Close"), ("?", "close", "Close")]

    def compose(self) -> ComposeResult:
        p = palette()
        legend = Text()
        legend.append("SCANNER  ·  Esc returns to the previous view\n", style=f"bold {p.accent}")
        legend.append(
            "  h Hot Contracts     b Smart Alerts       g Gamma Exposure\n"
            "  v Flow + RVOL       k Strike Heatmap     z Session Replay\n"
            "  i Custom filters    j Saved scanners     u Feed health\n"
            "  b then e Rules      b then z Replay the selected alert\n"
            "  Enter on a strike opens the focused contract\n"
            "  ≠ Shares and options disagree. Desktop alerts are opt-in under b.\n\n",
            style=p.text,
        )
        legend.append("TAPE SOURCES\n", style=f"bold {p.accent}")
        legend.append(
            "  EXEC  Individual execution        EST   Estimated volume update\n"
            "  HIST  Historical aggregate        UNK   Legacy source unknown\n"
            "  Only EXEC can be a whale, block or sweep. Side is inferred.\n"
            "  Yahoo premium uses a last price applied to a volume change.\n\n",
            style=p.muted,
        )
        legend.append("HOW BULLISH VS BEARISH IS IDENTIFIED\n", style=f"bold {p.accent}")
        legend.append("\nShares Tape (Lee-Ready Order Flow):\n", style=f"bold {p.ink}")
        legend.append("  • AA / ASK (at or above ask)   -> ", style=p.text)
        legend.append("▲ BULLISH / ▲▲ STRONG BULL\n", style=f"bold {p.up}")
        legend.append("  • BB / BID (at or below bid)   -> ", style=p.text)
        legend.append("▼ BEARISH / ▼▼ STRONG BEAR\n", style=f"bold {p.down}")
        legend.append("  • Inside spread / 1m bars      -> ", style=p.text)
        legend.append("Tick rule (UP = Bull, DN = Bear, MID = Neutral)\n", style=p.muted)
        legend.append(
            "  • Tags: WHALE (>=$1M), BLOCK (>=$250K / 10K sh), "
            "SWEEP (through NBBO), WS (live tick)\n",
            style=p.muted,
        )
        legend.append("\nOptions Tape (Quote Rule x Call/Put):\n", style=f"bold {p.ink}")
        legend.append("  • CALL bought at/above ASK     -> ", style=p.text)
        legend.append("▲ BULLISH\n", style=f"bold {p.up}")
        legend.append("  • PUT  sold   at/below BID     -> ", style=p.text)
        legend.append("▲ BULLISH (short put floor)\n", style=f"bold {p.up}")
        legend.append("  • PUT  bought at/above ASK     -> ", style=p.text)
        legend.append("▼ BEARISH\n", style=f"bold {p.down}")
        legend.append("  • CALL sold   at/below BID     -> ", style=p.text)
        legend.append("▼ BEARISH (call overwrite)\n", style=f"bold {p.down}")
        legend.append("  • Crossed at MID               -> ", style=p.text)
        legend.append("· NEUTRAL\n", style=p.muted)
        legend.append(
            "  • Tags: WHALE (>=$250K prem), SWEEP (>=$50K through NBBO), "
            "UNUS (Vol > 1.25x OI), 0DTE\n"
            "  • Day Puts vs Calls bar: Strictly tracks the current ET trading day's total\n"
            "    estimated notional and volume updates across near-term expirations.\n",
            style=p.muted,
        )
        legend.append("\nReading the display\n", style=f"bold {p.ink}")
        legend.append(
            "  • Chips plot up to 17 recent prices, newest at right. * marks a proxy.\n"
            "  • Flow bars compare premium to the largest loaded options row.\n"
            "  • Heat compares volume and OI separately across each expiry.\n"
            "    The central strike marks ATM, * marks max pain.\n",
            style=p.muted,
        )
        legend.append("\nIndex Mapping:\n", style=f"bold {p.ink}")
        legend.append(
            "  • DJI shows live ^DJI spot and routes shares/options tape via DIA (DJI*).\n"
            "  • SPX -> ^GSPC/SPY, NDX -> ^NDX/QQQ, RUT -> ^RUT/IWM, VIX -> ^VIX/VIXY.\n",
            style=p.muted,
        )
        legend.append("\nKeyboard Shortcuts:\n", style=f"bold {p.accent}")
        legend.append(
            "  a      Add ticker(s)        x / d  Remove ticker\n"
            "  f      Cycle filter         w      Toggle WHALE-only filter\n"
            "  c      Live Options Chain   Enter/Space  Expand/Collapse expiry\n"
            "  + / -  Expand/Collapse ALL  n      Solo one expiry  ,/. Step exp\n"
            "  m      Chain strikes ±15/30 0      Show ALL tickers\n"
            "  1-9    Focus ticker #1-9    [ / ]  Prev / Next ticker\n"
            "  s / o  Zoom Shares/Options  p      Pause / Resume tape\n"
            "  t/Home Jump to live top     e/End  Jump to start of day\n"
            "  l      Sidebar / strip      y      Select terminal theme\n"
            "  r      Reconcile full day   q      Quit cleanly\n",
            style=p.text,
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


class ChainSplit(Horizontal):
    """Report available width after sidebar and terminal size changes."""

    class Resized(Message):
        pass

    def on_resize(self, event: events.Resize) -> None:
        if event.size.width:
            self.post_message(self.Resized())
