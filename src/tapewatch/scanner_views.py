"""Keyboard-first scanner, alert center, and captured contract history."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import ModalScreen
from textual.widgets import DataTable, Static

from tapewatch.alerts import Alert, AlertKind
from tapewatch.classifier import format_count, format_dollars
from tapewatch.config import ticker_label
from tapewatch.feed import State, age_label
from tapewatch.models import ET, ActivityKind, OptionPrint
from tapewatch.scanner import REPEAT_COUNT, WINDOWS, HotContract, hot_contracts
from tapewatch.settings_views import RulesModal
from tapewatch.themes import palette
from tapewatch.widgets import format_et_time, premium_bar, sentiment_style, side_style

if TYPE_CHECKING:
    from tapewatch.app import TapeWatchApp


def number(value: str, color: str = "") -> Text:
    return Text(value, style=color or palette().text, justify="right")


def origin(kind: ActivityKind) -> Text:
    p = palette()
    return Text(
        kind.value,
        style={
            ActivityKind.EXECUTION: p.ink,
            ActivityKind.ESTIMATE: p.accent,
            ActivityKind.BACKFILL: p.muted,
            ActivityKind.UNKNOWN: p.dim,
        }[kind],
    )


def signed(value: float, *, dollars: bool = True) -> Text:
    p = palette()
    label = format_dollars(value) if dollars else f"{value:,.1f}"
    return number(
        ("+" if value > 0 else "") + label, p.up if value > 0 else p.down if value < 0 else p.dim
    )


class ScannerScreen(ModalScreen[None]):
    """Use a separate table so opening a scanner never moves either live tape."""

    BINDINGS = [("escape", "close", "Back"), ("q", "close", "Back")]
    AUTO_FOCUS = "DataTable"
    heading = ""
    shortcuts = ""
    table_id = "scan-grid"

    def __init__(self) -> None:
        super().__init__()
        self.grid = DataTable[Text](
            id=self.table_id,
            cursor_type="row",
            zebra_stripes=True,
            cursor_foreground_priority="renderable",
        )
        self.summary = Static("", classes="scan-summary", markup=False)
        self.note = Static("", classes="scan-note", markup=False)
        self.banner = Static("", classes="scan-banner", markup=False)
        self.footer = Static("", classes="scan-footer", markup=False)

    @property
    def desk(self) -> TapeWatchApp:
        return cast("TapeWatchApp", self.app)

    @property
    def filter_label(self) -> str:
        label = self.desk.option_filters.label
        return self.desk.sentiment_filter.value + (" · " + label if label else "")

    def compose(self) -> ComposeResult:
        yield self.banner
        yield self.summary
        yield self.grid
        yield self.note
        yield self.footer

    def title_line(self, context: str | Text = "", shortcuts: str | None = None) -> None:
        p = palette()
        line = Text(f"◆ TAPEWATCH   /   {self.heading.upper()}", style=f"bold {p.accent}")
        line.append("   ")
        if isinstance(context, Text):
            line.append_text(context)
        else:
            line.append(context, style=f"bold {p.ink}")
        self.banner.update(line)
        self.footer.update(Text("Esc  Back    " + (shortcuts or self.shortcuts), style=p.accent))

    def columns(self, *labels: str) -> None:
        self.grid.clear(columns=True)
        for label in labels:
            numeric = label.startswith(">")
            self.grid.add_column(Text(label.lstrip(">"), justify="right" if numeric else "left"))

    def center_row(self, row: int) -> None:
        self.grid.move_cursor(row=row, scroll=False, animate=False)

        def center() -> None:
            height = self.grid.content_size.height - self.grid.header_height
            self.grid.scroll_to(y=max(0, row - height // 2), animate=False, immediate=True)

        self.call_after_refresh(center)

    def action_close(self) -> None:
        self.dismiss()


class HotScreen(ScannerScreen):
    heading = "Hot Contracts"
    table_id = "hot-table"
    shortcuts = "1/2/3  Rank 1/5/15m    t  Live / Last capture    Enter  Contract"
    BINDINGS = [
        ("1", "rank(1)", "1 minute"),
        ("2", "rank(5)", "5 minutes"),
        ("3", "rank(15)", "15 minutes"),
        ("t", "reference", "Last capture"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.window = 5
        self._last_window = 0
        self.at_capture = False
        self.ranked: list[HotContract] = []
        self._events: dict[str, OptionPrint] = {}

    def on_mount(self) -> None:
        self.title_line()
        self.summary.update("Reading captured observations…")
        self.run_worker(self._load(), exclusive=True)
        self.set_interval(2, self._rank)

    async def _load(self) -> None:
        rows = await asyncio.to_thread(
            self.desk.storage.latest_observations,
            self.desk.scanner_scope,
            datetime.now(UTC),
            2 * max(WINDOWS),
        )
        self._events = {op.id: op for op in rows if op.is_observation}
        self._rank()

    def action_rank(self, minutes: int) -> None:
        self.window = minutes
        self._rank()

    def action_reference(self) -> None:
        self.at_capture = not self.at_capture
        self._rank()

    def _rank(self) -> None:
        if self.app.screen is not self:
            return
        now = datetime.now(UTC)
        symbols = self.desk.scanner_scope
        _, recent = self.desk.recent_activity(symbols)
        self._events.update((p.id, p) for p in recent if p.is_observation)
        latest = max(
            (p.timestamp for p in self._events.values() if p.timestamp <= now), default=now
        )
        cutoff = latest - timedelta(minutes=2 * max(WINDOWS))
        self._events = {k: v for k, v in self._events.items() if v.timestamp > cutoff}
        reference = latest if self.at_capture else now
        filtered = (op for op in self._events.values() if self.desk.matches_signal(op))
        ranked = hot_contracts(filtered, reference, self.window)
        scope = symbols[0] if len(symbols) == 1 else "WATCHLIST"
        health = self.desk.feed.summary(symbols, now)
        clock = "LIVE" if health.options == State.OK else health.options.value
        if self.at_capture:
            clock = "CAPTURE"
        p = palette()
        color = {
            State.OK: p.up,
            State.PARTIAL: p.hot,
            State.WAIT: p.muted,
            State.MISSED: p.down,
            State.STALE: p.down,
        }[health.options]
        title = Text(f"{scope}   {self.window}m   ", style=f"bold {p.ink}")
        title.append(clock, style=p.accent if self.at_capture else color)
        title.append(f" {reference.astimezone(ET):%m/%d %H:%M:%S} ET")
        self.title_line(title)
        divergent = [
            s for s in symbols if s in self.desk.snapshots and self.desk.snapshots[s].divergent
        ]
        unit = "contract" if len(ranked) == 1 else "contracts"
        label = f"{len(ranked)} {unit}  ·  {self.filter_label}  ·  EXEC + EST only"
        if not self.at_capture:
            label += f"   ·   Options {age_label(health.option_age)}   Coverage {health.coverage}"
        if divergent and not self.at_capture:
            label += "   ≠ Shares vs options  " + ", ".join(divergent)
        self.summary.update(label)
        if ranked == self.ranked and self.grid.columns and self._last_window == self.window:
            return
        self._last_window = self.window
        selected = self.ranked[self.grid.cursor_row].latest if self.ranked else None
        self.ranked = ranked
        self.columns(
            ">#",
            "Sym",
            "Contract",
            "Kind",
            f">{self.window}m prem",
            ">Δ $/min",
            ">Qty",
            ">Δ qty/min",
            ">Rpt 5m",
            "Relative",
            "Last flow",
            "Last ET",
        )
        p = palette()
        peak = max((r.windows[self.window].premium for r in ranked), default=0.0)
        focus = 0
        for i, row in enumerate(self.ranked):
            op = row.latest
            if selected and (op.symbol, op.contract_symbol) == (
                selected.symbol,
                selected.contract_symbol,
            ):
                focus = i
            m = row.windows[self.window]
            self.grid.add_row(
                number(str(i + 1), p.dim),
                Text(op.display_symbol, style=f"bold {p.ink}"),
                Text(op.contract_label, style=p.accent if op.contract_type == "CALL" else p.put),
                origin(ActivityKind.ESTIMATE if row.estimated else ActivityKind.EXECUTION),
                number(format_dollars(m.premium), f"bold {p.ink}"),
                signed(m.premium_change),
                number(format_count(m.contracts)),
                signed(m.volume_change, dollars=False),
                number(
                    f"×{row.repeats}" if row.repeats else "·",
                    f"bold {p.hot}" if row.repeats >= REPEAT_COUNT else p.dim,
                ),
                Text(premium_bar(m.premium, peak), style=sentiment_style(op.sentiment)),
                Text(op.sentiment.short_label, style=sentiment_style(op.sentiment)),
                Text(format_et_time(op.timestamp), style=p.muted),
            )
        if ranked:
            self.grid.move_cursor(row=focus, animate=False)
            self._describe(focus)
        else:
            self.note.update(
                "No matching observations recorded. HIST and UNK are excluded."
                if self.at_capture
                else "No matching updates. Press t for the last capture. HIST and UNK are excluded."
            )

    def _describe(self, index: int) -> None:
        if index < len(self.ranked):
            row = self.ranked[index]
            self.note.update(
                "    ".join(
                    f"{w}m  {format_dollars(row.windows[w].premium)}  ×{row.windows[w].contracts:,}"
                    for w in WINDOWS
                )
                + "    Δ vs preceding window"
            )

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self._describe(event.cursor_row)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        if event.cursor_row < len(self.ranked):
            op = self.ranked[event.cursor_row].latest
            self.app.push_screen(ContractScreen(op.symbol, [op.contract_symbol]))


class AlertsScreen(ScannerScreen):
    heading = "Smart Alerts"
    table_id = "alerts-table"
    shortcuts = "e  Rules    z  Replay alert    Enter  Contract    Space  Desktop on/off"
    BINDINGS = [
        ("space", "desktop", "Desktop"),
        ("b", "desktop", "Desktop"),
        ("e", "rules", "Rules"),
        ("z", "replay", "Replay alert"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.items: list[Alert] = []

    def on_mount(self) -> None:
        self._update_alerts()
        self.set_interval(1, self._update_alerts)

    def action_rules(self) -> None:
        self.app.push_screen(RulesModal(), lambda _: self._update_alerts())

    def action_replay(self) -> None:
        if self.grid.cursor_row < len(self.items):
            self.desk.replay_alert(self.items[self.grid.cursor_row])

    def action_desktop(self) -> None:
        self.desk.toggle_desktop()
        self._update_alerts()

    def _update_alerts(self) -> None:
        if self.app.screen is not self:
            return
        self.desk.alerts.unread = 0
        status = "ON" if self.desk.desktop_enabled else "OFF"
        self.title_line(f"WATCHLIST   ·   Desktop {status}")
        items = list(self.desk.alerts.history)
        prefs = self.desk.preferences
        health = self.desk.feed.summary(self.desk.tickers, datetime.now(UTC))
        rule = prefs.default_rule
        count = f"{len(items)} alerts" if items else "No alerts yet"
        if len(items) == 1:
            count = "1 alert"
        custom = ", ".join(prefs.overrides) or "None"
        self.summary.update(
            f"{count}   ·   Quotes {health.quotes}   Options {health.options}   ·   "
            f"Default  {rule.scanner or 'All signals'}   ·   Overrides  {custom}"
        )
        self.note.update(
            "EXEC whales only   ·   Repeat and reversal window 5m   ·   "
            "Linked scanners monitor options only"
        )
        if items == self.items and self.grid.columns:
            return
        cursor = self.grid.cursor_row
        selected = self.items[cursor] if cursor and cursor < len(self.items) else None
        self.items = items
        self.columns("Time ET", "Alert", "Symbol", "Kind", "Activity")
        p = palette()
        for item in items:
            self.grid.add_row(
                Text(format_et_time(item.timestamp), style=p.muted),
                Text(
                    item.kind.value,
                    style=f"bold {p.hot}" if item.kind == AlertKind.WHALE else p.accent,
                ),
                Text(ticker_label(item.symbol), style=f"bold {p.ink}"),
                origin(item.activity),
                Text(item.detail),
            )
        if selected in items:
            self.grid.move_cursor(row=items.index(selected), animate=False)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        op = self.items[event.cursor_row].contract
        if op:
            self.app.push_screen(ContractScreen(op.symbol, [op.contract_symbol]))


class ContractScreen(ScannerScreen):
    heading = "Contract history"
    table_id = "contract-table"
    BINDINGS = [
        Binding("tab", "other", "Switch leg", priority=True),
        ("r", "reload", "Refresh"),
        ("comma", "page(-1)", "Newer"),
        ("full_stop", "page(1)", "Older"),
    ]
    PAGE = 500

    def __init__(self, symbol: str, contracts: list[str]) -> None:
        super().__init__()
        self.symbol = symbol
        self.contracts = contracts
        self.index = self.page_start = 0
        self.items: list[OptionPrint] = []

    def on_mount(self) -> None:
        self.action_reload()

    def action_other(self) -> None:
        if len(self.contracts) > 1:
            self.index = 1 - self.index
            self.action_reload()

    def action_reload(self) -> None:
        self.items = []
        self.page_start = 0
        contract = self.contracts[self.index]
        keys = "Tab  Switch leg    " if len(self.contracts) > 1 else ""
        self.title_line(
            f"{ticker_label(self.symbol)}   {contract}", keys + "r  Refresh    ,/.  Newer / Older"
        )
        self.columns(
            "Date ET",
            "Time",
            "Kind",
            ">Size",
            ">Price",
            ">Premium",
            ">Volume",
            ">OI",
            "Side",
            "Flow",
            "Tags",
        )
        self.summary.update("Loading retained history…")
        self.note.update("All captures · Tape filters do not apply here")
        self.run_worker(self._load(contract), exclusive=True)

    async def _load(self, contract: str) -> None:
        _, items = await self.desk.recorded_activity([self.symbol], contract=contract)
        self.items = await asyncio.to_thread(
            sorted, items, key=lambda op: op.timestamp, reverse=True
        )
        self._draw()

    def action_page(self, direction: int) -> None:
        offset = self.page_start + direction * self.PAGE
        if 0 <= offset < len(self.items):
            self.page_start = offset
            self._draw()

    def _draw(self) -> None:
        self.grid.clear()
        if not self.items:
            self.summary.update("No captured activity for this contract yet.")
            return
        total = len(self.items)
        end = min(total, self.page_start + self.PAGE)
        self.summary.update(
            f"{self.items[0].contract_label}   ·   {sum(op.size for op in self.items):,} contracts"
            f"   ·   {format_dollars(sum(op.premium for op in self.items))} captured premium"
            f"   ·   Rows {self.page_start + 1}–{end} of {total:,}"
        )
        for op in self.items[self.page_start : end]:
            self.grid.add_row(
                Text(op.timestamp.astimezone(ET).strftime("%Y-%m-%d"), style=palette().muted),
                Text(format_et_time(op.timestamp)),
                origin(op.activity),
                number(f"{op.size:,}"),
                number(f"{op.price:.2f}"),
                number(format_dollars(op.premium)),
                number(f"{op.volume:,}"),
                number(f"{op.open_interest:,}"),
                Text(op.side.value, style=side_style(op.side.value)),
                Text(op.sentiment.short_label, style=sentiment_style(op.sentiment)),
                Text(" ".join(op.tags), style=palette().muted),
                key=op.id,
            )
        self.note.update(
            "EXEC  Individual execution    EST  Volume estimate    HIST  Backfill    UNK  Legacy"
        )
