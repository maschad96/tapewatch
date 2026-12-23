"""Watchlist polling status with per-symbol coverage and missing expirations."""

from __future__ import annotations

from datetime import UTC, datetime

from rich.style import Style
from rich.text import Text

from tapewatch.config import ticker_label
from tapewatch.feed import FeedSummary, State, age_label, stale_after
from tapewatch.scanner_views import ScannerScreen, number
from tapewatch.themes import palette


def _light(state: State, label: str, age: float | None, *, compact: bool = False) -> Text:
    p = palette()
    symbol, color = {
        State.OK: ("●", p.up),
        State.WAIT: ("○", p.muted),
        State.PARTIAL: ("◐", p.hot),
        State.MISSED: ("×", p.down),
        State.STALE: ("!", p.down),
    }[state]
    cell = Text().append(symbol + " ", style=f"bold {color}")
    if label:
        cell.append(label + " ", style=p.text)
    if state != State.OK:
        cell.append(state.value, style=f"bold {color}")
        if age is not None or not compact:
            cell.append(" ")
    if age is not None or not compact:
        cell.append(age_label(age), style=p.ink)
    return cell


def feed_line(health: FeedSummary, width: int, scanner: str = "") -> Text:
    p = palette()
    line = Text(no_wrap=True, overflow="ellipsis")
    small = width < 96
    gap = "  " if small else "    "
    line.append("u ", style=f"bold {p.accent}")
    if not small:
        line.append("FEEDS" + gap, style=p.muted)
    line.append(_light(health.quotes, "Q" if small else "QUOTES", health.quote_age, compact=True))
    line.append(gap)
    line.append(
        _light(health.options, "OPT" if small else "OPTIONS", health.option_age, compact=True)
    )
    line.append(gap + ("EXP " if small else "COVERAGE "), style=p.muted)
    line.append(health.coverage, style=p.hot if health.options == State.PARTIAL else p.ink)
    line.append(gap + ("MISS " if small else "MISSES "), style=p.muted)
    line.append(str(health.misses), style=p.hot if health.misses else p.text)
    line.stylize(Style.from_meta({"@click": "app.feed_health"}))
    if scanner or width >= 80:
        label = "j " + (scanner or "Scanners")
        line.append(" " * max(2, width - line.cell_len - len(label) - 2))
        line.append(label, style=f"bold {p.accent}")
        line.stylize(Style.from_meta({"@click": "app.saved_scanners"}), len(line) - len(label))
    return line


class FeedScreen(ScannerScreen):
    heading = "Feed Health"
    table_id = "feed-table"
    shortcuts = "↑/↓  Inspect ticker    Ages since last successful poll"

    def on_mount(self) -> None:
        self.title_line("WATCHLIST   /   REST")
        self.columns(
            "Symbol", "Quotes", ">Miss", "Options", ">Miss", "Source", ">Expiries", "Missing"
        )
        self._update_health()
        self.set_interval(1, self._update_health)

    def _update_health(self) -> None:
        now = datetime.now(UTC)
        monitor = self.desk.feed
        p = palette()
        symbols = self.desk.tickers
        total = monitor.summary(symbols, now)
        self.summary.update(
            f"{len(symbols)} symbols   ·   Coverage {total.coverage} requested expiries   ·   "
            f"{total.misses} missed or partial polls this session"
            if symbols
            else "Add a ticker to begin monitoring."
        )
        self.note.update(
            f"Stale after {stale_after(monitor.quote_interval):g}s for quotes and "
            f"{stale_after(monitor.option_interval):g}s for options. "
            "A quiet poll counts as a success. Gaps resume as HIST."
        )
        if self.grid.row_count != len(symbols):
            self.grid.clear()
        for i, sym in enumerate(symbols):
            health = monitor.for_symbol(sym)
            q, o = health.quotes, health.options
            report = o.latest
            coverage = "—"
            missing = ""
            if report and report.requested:
                coverage = f"{len(report.received)}/{len(report.requested)}"
                missing = "  ".join(f"{d:%m/%d}" for d in report.missing)
            if report and report.limited:
                missing = "Page limit"
            cells = (
                Text(ticker_label(sym), style=f"bold {p.ink}"),
                _light(q.state(now, monitor.quote_interval), "", q.age(now)),
                number(str(q.misses), p.hot if q.misses else p.muted),
                _light(o.state(now, monitor.option_interval), "", o.age(now)),
                number(str(o.misses), p.hot if o.misses else p.muted),
                Text(report.source.upper() if report else "—", style=p.muted),
                number(coverage),
                Text(missing or "—", style=p.hot if missing else p.dim),
            )
            if i >= self.grid.row_count:
                self.grid.add_row(*cells, key=sym)
            else:
                for key, value in zip(self.grid.columns, cells, strict=True):
                    self.grid.update_cell(sym, key, value, update_width=True)
