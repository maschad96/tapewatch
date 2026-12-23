"""Intraday flow, captured premium matrix, and model-based gamma exposure."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime

from rich.text import Text

from tapewatch.chain_view import heat_style
from tapewatch.classifier import format_dollars
from tapewatch.config import ticker_label
from tapewatch.gamma import GammaReport, gamma_report
from tapewatch.models import (
    ActivityKind,
    OptionChainSnapshot,
    OptionPrint,
    SharePrint,
    resolve_trading_day,
)
from tapewatch.relative import (
    SPAN,
    RelativeVolume,
    Volume,
    baseline,
    captured_volume,
    compare,
    window_start,
)
from tapewatch.scanner import flow_series, strike_totals
from tapewatch.scanner_views import ScannerScreen, number, signed
from tapewatch.themes import palette
from tapewatch.widgets import format_et_time, premium_bar, sparkline


def _strike(value: float) -> str:
    return f"{value:,.3f}".rstrip("0").rstrip(".")


class SymbolScreen(ScannerScreen):
    BINDINGS = [
        ("left_square_bracket", "symbol(-1)", "Previous ticker"),
        ("right_square_bracket", "symbol(1)", "Next ticker"),
        ("r", "reload", "Refresh"),
    ]
    shortcuts = "[ / ]  Ticker    r  Refresh"

    def __init__(self, symbol: str) -> None:
        super().__init__()
        self.symbol = symbol

    def on_mount(self) -> None:
        self.start()

    def action_symbol(self, step: int) -> None:
        tickers = self.desk.tickers
        if self.symbol in tickers and len(tickers) > 1:
            self.symbol = tickers[(tickers.index(self.symbol) + step) % len(tickers)]
            self.start()

    def start(self) -> None:
        self.title_line(ticker_label(self.symbol))
        self.summary.update("Loading…")
        self.note.update("")
        self.grid.clear(columns=True)
        self.action_reload()

    def action_reload(self) -> None:
        self.run_worker(self.load(), exclusive=True)

    async def load(self) -> None:
        raise NotImplementedError


class CaptureScreen(SymbolScreen):
    options_only = False

    def __init__(self, symbol: str) -> None:
        super().__init__(symbol)
        self.capture_day = resolve_trading_day()
        self._latest: tuple[str | None, ...] = ()

    def on_mount(self) -> None:
        # Textual calls the base on_mount to initiate the first read.
        self.set_interval(8, self._check_captures)

    def _signature(self) -> tuple[str | None, ...]:
        shares, options = self.desk.recent_activity([self.symbol])
        return (
            shares[0].id if shares and not self.options_only else None,
            options[0].id if options else None,
            options[-1].id if options else None,
        )

    def _check_captures(self) -> None:
        if self.app.screen is self and self._signature() != self._latest:
            self.action_reload()

    async def load(self) -> None:
        self._latest = self._signature()
        day = resolve_trading_day()
        symbols = [self.symbol]
        shares, options = await self.desk.recorded_activity(
            symbols, day, options_only=self.options_only
        )
        if not shares and not options:
            # Preserve context before the open. Do not mix dates into one intraday series.
            days = await asyncio.to_thread(self.desk.storage.recorded_days, symbols)
            for previous in days:
                if previous >= day:
                    continue
                shares, options = await self.desk.recorded_activity(
                    symbols, previous, options_only=self.options_only
                )
                if shares or options:
                    day = previous
                    break
        self.capture_day = day
        self.title_line(f"{ticker_label(self.symbol)}   ·   {day} ET")
        await self.draw(shares, options)

    def filter_options(self, options: list[OptionPrint]) -> list[OptionPrint]:
        options = [p for p in options if self.desk.matches_signal(p)]
        estimated = any(p.activity != ActivityKind.EXECUTION for p in options)
        info = "Includes estimates / aggregates" if estimated else "Captured activity"
        self.note.update(f"{info}    ·    Options filter  {self.filter_label}")
        return options

    async def draw(self, shares: list[SharePrint], options: list[OptionPrint]) -> None:
        raise NotImplementedError


class FlowScreen(CaptureScreen):
    heading = "Flow Chart"
    table_id = "flow-table"

    def __init__(self, symbol: str) -> None:
        super().__init__(symbol)
        self._slot: tuple[str, datetime] | None = None
        self._past: list[Volume] = []

    def _signature(self) -> tuple[str | None, ...]:
        # Re-evaluate even during a quiet interval when neither tape gains a row.
        return (
            *super()._signature(),
            str(int(datetime.now(UTC).timestamp() // SPAN.total_seconds())),
        )

    async def _rvol(self, shares: list[SharePrint], options: list[OptionPrint]) -> Text:
        p = palette()
        start = window_start(self.capture_day, datetime.now(UTC))
        line = Text().append("RVOL  ", style=f"bold {p.accent}")
        if not start:
            line.append("Waiting for the first full interval at 09:35 ET", style=p.muted)
            return line
        key = self.symbol, start
        if key != self._slot:
            self._past = await asyncio.to_thread(baseline, self.desk.storage, self.symbol, start)
            self._slot = key
        current = await asyncio.to_thread(captured_volume, start, shares, options)
        line.append(f"{start:%H:%M}–{start + SPAN:%H:%M} ET", style=p.ink)
        line.append("   ·   All captures   ·   Same five minutes on prior days", style=p.muted)

        def metric(label: str, result: RelativeVolume) -> None:
            line.append(f"\n{label:<11}", style=p.text)
            if result.current is None:
                line.append("—   Missing one or more minutes", style=p.muted)
            elif result.ratio is None:
                line.append(
                    f"—   {result.current:,} captured   ·   No comparable history", style=p.muted
                )
            else:
                line.append(
                    f"{result.ratio:.2f}×", style=f"bold {p.hot if result.ratio >= 2 else p.ink}"
                )
                unit = "day" if result.sessions == 1 else "days"
                line.append(
                    f"   {result.current:,} vs {result.average:,.0f} avg"
                    f"   ·   {result.sessions} {unit}",
                    style=p.text,
                )

        metric("Shares", compare(current.shares, [v.shares for v in self._past]))
        metric("Contracts", compare(current.contracts, [v.contracts for v in self._past]))
        return line

    async def draw(self, shares: list[SharePrint], options: list[OptionPrint]) -> None:
        rvol = await self._rvol(shares, options)
        options = self.filter_options(options)
        width = max(12, min(160, self.app.size.width - 47))
        series = await asyncio.to_thread(flow_series, shares, options, width)
        self.columns("Series", ">Latest", "Intraday  →", ">Low", ">High")
        self.grid.show_cursor = False
        if not series:
            self.summary.update(
                Text("No matching intraday activity for this ticker.\n").append(rvol)
            )
            return
        p = palette()
        snap = self.desk.snapshots.get(self.symbol)
        span = f"{format_et_time(series.start)} – {format_et_time(series.end)} ET"
        label = f"{span}   ·   {len(shares):,} share rows   ·   {len(options):,} option rows"
        if snap and snap.divergent and self.capture_day == resolve_trading_day():
            label += "   ≠ Shares and options diverge"
        self.summary.update(Text(label + "\n\n", style=p.text).append(rvol))

        def trace(name: str, values: list[float | None], color: str, dollars: bool) -> None:
            samples = [v for v in values if v is not None]
            if not samples:
                self.grid.add_row(Text(name, style=color), number("—"), Text("No captures"))
                return

            def fmt(value: float) -> str:
                return format_dollars(value) if dollars else f"{value:,.2f}"

            plot = sparkline(samples, width).rjust(len(values))
            self.grid.add_row(
                Text(name, style=f"bold {color}"),
                number(fmt(samples[-1]), color),
                Text(plot, style=color),
                number(fmt(min(samples)), p.muted),
                number(fmt(max(samples)), p.muted),
            )

        trace("Price", [pt.price for pt in series.points], p.accent, False)
        trace("VWAP", [pt.vwap for pt in series.points], p.put, False)
        trace("Bull prem", [pt.bullish for pt in series.points] if options else [], p.up, True)
        trace("Bear prem", [pt.bearish for pt in series.points] if options else [], p.down, True)
        self.note.update(
            f"Captured VWAP · Cumulative directional premium · Independent scales "
            f"· Options {self.filter_label}\n"
            "EST and HIST use approximate prices. Lines carry the last value across gaps."
        )


class HeatmapScreen(CaptureScreen):
    heading = "Strike Heatmap"
    table_id = "heatmap-table"
    options_only = True

    def __init__(self, symbol: str) -> None:
        super().__init__(symbol)
        self.strikes: list[float] = []

    async def draw(self, shares: list[SharePrint], options: list[OptionPrint]) -> None:
        options = self.filter_options(options)
        totals = await asyncio.to_thread(strike_totals, options)
        # Preserve the inspected strike and its screen position when new expiries
        # or strikes arrive, even if a different cell becomes the new peak.
        selected = self.strikes[self.grid.cursor_row] if self.grid.row_count else None
        position = self.grid.cursor_row - self.grid.scroll_y
        left = self.grid.scroll_x
        strikes = sorted({k[0] for k in totals})
        self.strikes = strikes
        expiries = sorted({k[1] for k in totals})
        self.columns(">Strike", ">Total", *(f">{d:%y-%m-%d}" for d in expiries))
        self.grid.fixed_columns = 2
        if not totals:
            self.summary.update("No captured premium matches these filters.")
            return
        p = palette()
        best = max(totals, key=lambda k: totals[k])
        peak = totals[best]
        self.summary.update(
            f"Calls + puts   {format_dollars(sum(totals.values()))}   ·   "
            f"Peak  {_strike(best[0])}  {best[1]}  {format_dollars(peak)}"
        )
        for strike in strikes:
            cells = [totals.get((strike, d), 0) for d in expiries]
            self.grid.add_row(
                number(_strike(strike), f"bold {p.ink}"),
                number(format_dollars(sum(cells)), p.accent),
                *(
                    number(
                        format_dollars(v),
                        (f"bold {p.hot}" if v == peak else p.text) + heat_style(v, peak, p.accent),
                    )
                    if v
                    else number("·", p.dim)
                    for v in cells
                ),
            )
        if selected is not None and selected in strikes:
            row = strikes.index(selected)
            self.grid.move_cursor(row=row, animate=False, scroll=False)
            self.call_after_refresh(
                self.grid.scroll_to, x=left, y=max(0, row - position), animate=False, immediate=True
            )
        else:
            self.center_row(strikes.index(best[0]))


class GammaScreen(SymbolScreen):
    heading = "Gamma Exposure"
    table_id = "gamma-table"
    shortcuts = "[ / ]  Ticker    ,/.  Expiry    r  Refresh"
    BINDINGS = [
        ("comma", "expiry(-1)", "Previous expiry"),
        ("full_stop", "expiry(1)", "Next expiry"),
    ]

    def __init__(self, symbol: str) -> None:
        super().__init__(symbol)
        self.expiration: date | None = None
        self.chain: OptionChainSnapshot | None = None

    def start(self) -> None:
        self.chain = None
        self.expiration = None
        app = self.desk
        if app.chain_mode and app.chain_symbol == self.symbol:
            self.expiration = app.chain_active_exp
            if self.expiration in app.chain_snapshots:
                self.chain = app.chain_snapshots[self.expiration]
        if self.chain:
            self.run_worker(self._render_chain(self.chain), exclusive=True)
        else:
            super().start()

    def action_expiry(self, step: int) -> None:
        if not self.chain or self.chain.expiration not in self.chain.expirations:
            return
        dates = self.chain.expirations
        self.expiration = dates[(dates.index(self.chain.expiration) + step) % len(dates)]
        self.action_reload()

    async def load(self) -> None:
        self.summary.update("Loading option chain…")
        try:
            chain = await self.desk.provider.fetch_option_chain(
                self.symbol, self.expiration, self.desk.snapshots.get(self.symbol)
            )
        except Exception:
            chain = None
        if not chain or (self.expiration and self.expiration != chain.expiration):
            self.columns(">Strike", ">Calls", ">Puts", ">Net")
            self.summary.update("Chain unavailable for this expiry. Press r to retry.")
            self.note.update("")
            return
        self.chain = chain
        self.expiration = chain.expiration
        await self._render_chain(chain)

    async def _render_chain(self, chain: OptionChainSnapshot) -> None:
        self.title_line(
            f"{ticker_label(self.symbol)}   ·   {chain.expiration}   ·   "
            f"Spot {chain.spot_price:,.2f}   ·   {format_et_time(chain.fetched_at)} ET"
        )
        report = await asyncio.to_thread(gamma_report, chain)
        self._draw(report, chain.spot_price)

    def _draw(self, report: GammaReport, spot: float) -> None:
        p = palette()
        self.columns(">Strike", ">Calls +", ">Puts −", ">Net GEX", "Net magnitude", ">Gross")
        if not report.included:
            self.summary.update("GEX unavailable · Need spot, open interest and gamma or IV.")
            self.note.update("No exposure inferred from missing inputs.")
            return
        levels = "   ".join(_strike(r.strike) for r in report.concentrations)
        flip = (
            f"{report.flip:,.2f}"
            if report.flip
            else ("incomplete IV" if report.modeled < report.included else "none within ±20%")
        )
        label = Text("Estimated net per 1%  ", style=p.muted)
        if report.included < report.total:
            label = Text(f"PARTIAL  {report.covered_oi / report.total_oi:.1%} OI   ", style=p.hot)
            label.append("Est. net per 1%  ", style=p.muted)
        label.append_text(signed(report.net))
        label.append(f"    Flip  {flip}    Gross leaders  {levels or '—'}", style=p.ink)
        self.summary.update(label)
        self.note.update(
            f"{report.included}/{report.total} open legs covered · Assumed long calls / short puts"
            " · Fixed IV and OI · Dealer positions unknown"
        )
        peak = max(abs(row.net) for row in report.strikes)
        leaders = set(report.concentrations)
        for r in report.strikes:
            missing = r.calls is None and r.puts is None
            self.grid.add_row(
                number(_strike(r.strike), f"bold {p.ink}"),
                number(format_dollars(r.calls), p.up)
                if r.calls is not None
                else number("—", p.dim),
                number(format_dollars(r.puts), p.down)
                if r.puts is not None
                else number("—", p.dim),
                number("—", p.dim) if missing else signed(r.net),
                Text(premium_bar(abs(r.net), peak, 16), style=p.up if r.net > 0 else p.down),
                number("—", p.dim)
                if missing
                else number(format_dollars(r.gross), p.hot if r in leaders else p.text),
            )
        nearest = min(
            range(len(report.strikes)), key=lambda i: abs(report.strikes[i].strike - spot)
        )
        self.center_row(nearest)
