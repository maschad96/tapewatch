"""Main Tapewatch Textual application with dual Shares & Options live tapes."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Literal

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical
from textual.widgets import Button, DataTable, Footer, Static

from tapewatch.classifier import format_count, format_dollars
from tapewatch.config import Settings, WatchlistStore
from tapewatch.models import (
    ET,
    DailyOptionsSummary,
    MarketSession,
    OptionPrint,
    SentimentFilter,
    SharePrint,
    TickerSnapshot,
    resolve_trading_day,
)
from tapewatch.providers import DataProvider, YahooProvider, build_provider
from tapewatch.storage import TapeStorage
from tapewatch.widgets import (
    AddTickerModal,
    HeaderPulseBar,
    HelpModal,
    RemoveTickerModal,
    SentimentInspector,
    TickerChip,
    format_et_time,
    render_daily_puts_calls,
    sentiment_style,
    side_style,
)

FILTER_ORDER: tuple[SentimentFilter, ...] = (
    SentimentFilter.ALL,
    SentimentFilter.BULLISH,
    SentimentFilter.BEARISH,
    SentimentFilter.UNUSUAL,
)


class TapeWatchApp(App[None]):
    """Real-time Shares & Options Tape TUI with Bullish/Bearish order-flow analysis."""

    CSS_PATH = "styles.tcss"
    TITLE = "Tapewatch"

    BINDINGS = [
        Binding("a", "add_ticker", "Add Ticker"),
        Binding("x", "remove_ticker", "Remove Ticker"),
        Binding("d", "remove_ticker", "Remove", show=False),
        Binding("f", "cycle_filter", "Filter"),
        Binding("p", "toggle_pause", "Pause"),
        Binding("r", "force_refresh", "Refresh"),
        Binding("s", "zoom_shares", "Zoom Shares"),
        Binding("o", "zoom_options", "Zoom Options"),
        Binding("0", "focus_all", "All"),
        Binding("1", "focus_idx(0)", "1", show=False),
        Binding("2", "focus_idx(1)", "2", show=False),
        Binding("3", "focus_idx(2)", "3", show=False),
        Binding("4", "focus_idx(3)", "4", show=False),
        Binding("5", "focus_idx(4)", "5", show=False),
        Binding("6", "focus_idx(5)", "6", show=False),
        Binding("7", "focus_idx(6)", "7", show=False),
        Binding("8", "focus_idx(7)", "8", show=False),
        Binding("9", "focus_idx(8)", "9", show=False),
        Binding("[", "prev_ticker", "Prev", show=False),
        Binding("]", "next_ticker", "Next", show=False),
        Binding("question_mark", "show_help", "Legend"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(
        self,
        settings: Settings | None = None,
        provider: DataProvider | None = None,
        tickers_override: list[str] | None = None,
        enable_background_tasks: bool = True,
    ) -> None:
        super().__init__()
        self.settings = settings or Settings()
        self.watchlist_store = WatchlistStore(self.settings.resolved_watchlist_path)
        self.storage = TapeStorage(
            self.settings.resolved_db_path, max_per_table=self.settings.max_prints * 2
        )
        self.provider: DataProvider = provider or build_provider(self.settings)
        self._enable_bg = enable_background_tasks

        if tickers_override is not None:
            self.tickers: list[str] = list(tickers_override)
        else:
            self.tickers = self.watchlist_store.load()

        self.snapshots: dict[str, TickerSnapshot] = {}
        self.share_prints: list[SharePrint] = []
        self.option_prints: list[OptionPrint] = []
        self._share_ids: set[str] = set()
        self._option_ids: set[str] = set()
        self._paused_shares: list[SharePrint] = []
        self._paused_options: list[OptionPrint] = []
        self._visible_shares: dict[str, SharePrint] = {}
        self._visible_options: dict[str, OptionPrint] = {}

        self.active_ticker: str | None = None  # None = ALL watched tickers
        self.sentiment_filter: SentimentFilter = SentimentFilter.ALL
        self.paused: bool = False
        self.zoom_mode: Literal["split", "shares", "options"] = "split"
        self.last_error: str = ""
        self._bg_tasks: list[asyncio.Task[None]] = []

    def compose(self) -> ComposeResult:
        yield HeaderPulseBar(id="header-bar")
        yield HorizontalScroll(id="watchlist-strip")
        with Horizontal(id="tapes-container"):
            with Vertical(id="shares-pane", classes="tape-pane"):
                yield Static("SHARES TAPE", id="shares-header", classes="pane-header")
                yield DataTable(id="shares-table", cursor_type="row", zebra_stripes=True)
            with Vertical(id="options-pane", classes="tape-pane"):
                yield Static("OPTIONS TAPE", id="options-header", classes="pane-header")
                yield Static("DAY PUTS vs CALLS", id="options-day-bar", classes="pane-subbar")
                yield DataTable(id="options-table", cursor_type="row", zebra_stripes=True)
        yield SentimentInspector(id="inspector")
        yield Footer()

    async def on_mount(self) -> None:
        self._setup_tables()
        await self._rebuild_watchlist_strip()

        # Hydrate cached prints immediately so UI is populated instantaneously
        cached_sh = self.storage.load_shares(self.tickers, limit=self.settings.max_prints)
        cached_op = self.storage.load_options(self.tickers, limit=self.settings.max_prints)
        if cached_sh:
            self._ingest_shares(cached_sh, persist=False)
        if cached_op:
            self._ingest_options(cached_op, persist=False)

        self._render_all()
        self.set_interval(1.0, self._tick_clock)

        if self._enable_bg:
            self._bg_tasks.append(asyncio.create_task(self._bootstrap_and_poll()))
            self._bg_tasks.append(asyncio.create_task(self._ws_loop()))

    async def on_unmount(self) -> None:
        for task in self._bg_tasks:
            task.cancel()
        for task in self._bg_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._bg_tasks.clear()
        with contextlib.suppress(Exception):
            await self.provider.close()
        with contextlib.suppress(Exception):
            self.storage.close()

    def _setup_tables(self) -> None:
        sh = self.query_one("#shares-table", DataTable)
        sh.add_columns("Time", "Sym", "Price", "Size", "Value", "Side", "Signal", "Tag")

        op = self.query_one("#options-table", DataTable)
        op.add_columns("Time", "Sym", "Contract", "Px", "Vol/OI", "Prem", "Side", "Signal", "Tag")

    async def _rebuild_watchlist_strip(self) -> None:
        strip = self.query_one("#watchlist-strip", HorizontalScroll)
        await strip.remove_children()

        all_chip = TickerChip(None, hotkey="0")
        all_chip.set_active(self.active_ticker is None)
        await strip.mount(all_chip)

        for idx, sym in enumerate(self.tickers):
            hk = str(idx + 1) if idx < 9 else ""
            chip = TickerChip(sym, hotkey=hk)
            chip.set_active(self.active_ticker == sym)
            await strip.mount(chip)

        await strip.mount(Button("+ Add", id="add-chip-btn"))
        self._refresh_chips()

    async def _bootstrap_and_poll(self) -> None:
        """Initial full load (quotes + 1m intraday shares + options) followed by live loops."""
        await self._refresh_cycle(initial=True)
        last_opt_poll = asyncio.get_running_loop().time()

        while True:
            await asyncio.sleep(self.settings.quote_interval)
            now_mono = asyncio.get_running_loop().time()
            poll_opts = (now_mono - last_opt_poll) >= self.settings.options_interval
            await self._refresh_cycle(initial=False, include_options=poll_opts)
            if poll_opts:
                last_opt_poll = now_mono

    async def _refresh_cycle(self, *, initial: bool = False, include_options: bool = True) -> None:
        if not self.tickers:
            return
        try:
            snaps, delta_shares = await self.provider.fetch_quotes(self.tickers, self.snapshots)
            for sym, snap in snaps.items():
                self.snapshots[sym] = snap
            if delta_shares:
                self._ingest_shares(delta_shares, persist=True)

            if initial:
                init_shares = await self.provider.fetch_initial_shares(self.tickers, self.snapshots)
                if init_shares:
                    self._ingest_shares(init_shares, persist=True)

            if include_options:
                opt_prints = await self.provider.fetch_options_tape(
                    self.tickers, self.snapshots, initial=initial
                )
                if opt_prints:
                    self._ingest_options(opt_prints, persist=True)

            self.last_error = ""
            self._recompute_flow_metrics()
            self._render_all()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = f"Feed warning: {exc}"
            self._render_header()

    async def _ws_loop(self) -> None:
        try:
            async for snap, pr in self.provider.stream_live_shares(
                lambda: list(self.tickers),
                lambda: dict(self.snapshots),
            ):
                changed = False
                if snap is not None and snap.symbol in self.tickers:
                    self.snapshots[snap.symbol] = snap
                    changed = True
                if pr is not None and pr.symbol in self.tickers:
                    self._ingest_shares([pr], persist=True)
                    changed = True
                if changed:
                    self._recompute_flow_metrics()
                    self._render_all()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = f"Stream reconnecting: {exc}"
            self._render_header()

    def _ingest_shares(self, prints: list[SharePrint], *, persist: bool) -> None:
        fresh: list[SharePrint] = []
        for p in prints:
            if p.symbol not in self.tickers or p.id in self._share_ids:
                continue
            self._share_ids.add(p.id)
            fresh.append(p)
        if not fresh:
            return

        if persist:
            self.storage.save_shares(fresh)

        if self.paused:
            self._paused_shares.extend(fresh)
            return

        self.share_prints.extend(fresh)
        self.share_prints.sort(key=lambda p: p.timestamp, reverse=True)
        if len(self.share_prints) > self.settings.max_prints:
            self.share_prints = self.share_prints[: self.settings.max_prints]
            self._share_ids = {p.id for p in self.share_prints}

    def _ingest_options(self, prints: list[OptionPrint], *, persist: bool) -> None:
        fresh: list[OptionPrint] = []
        for p in prints:
            if p.symbol not in self.tickers or p.id in self._option_ids:
                continue
            self._option_ids.add(p.id)
            fresh.append(p)
        if not fresh:
            return

        if persist:
            self.storage.save_options(fresh)

        if self.paused:
            self._paused_options.extend(fresh)
            return

        self.option_prints.extend(fresh)
        self.option_prints.sort(key=lambda p: (p.timestamp, p.premium), reverse=True)
        if len(self.option_prints) > self.settings.max_prints:
            self.option_prints = self.option_prints[: self.settings.max_prints]
            self._option_ids = {p.id for p in self.option_prints}

    def _recompute_flow_metrics(self) -> None:
        for snap in self.snapshots.values():
            snap.share_bull_dollars = 0.0
            snap.share_bear_dollars = 0.0
            snap.share_bull_count = 0
            snap.share_bear_count = 0
            snap.option_bull_dollars = 0.0
            snap.option_bear_dollars = 0.0
            snap.option_call_dollars = 0.0
            snap.option_put_dollars = 0.0
            snap.option_bull_count = 0
            snap.option_bear_count = 0
            snap.top_bull_contract = ""
            snap.top_bear_contract = ""

        for pr in self.share_prints:
            sh_snap = self.snapshots.get(pr.symbol)
            if sh_snap is None:
                continue
            if pr.sentiment.is_bullish:
                sh_snap.share_bull_dollars += pr.notional
                sh_snap.share_bull_count += 1
            elif pr.sentiment.is_bearish:
                sh_snap.share_bear_dollars += pr.notional
                sh_snap.share_bear_count += 1

        top_bull: dict[str, tuple[float, str]] = {}
        top_bear: dict[str, tuple[float, str]] = {}
        for opt in self.option_prints:
            op_snap = self.snapshots.get(opt.symbol)
            if op_snap is None:
                continue
            if opt.contract_type == "CALL":
                op_snap.option_call_dollars += opt.premium
            else:
                op_snap.option_put_dollars += opt.premium
            if opt.sentiment.is_bullish:
                op_snap.option_bull_dollars += opt.premium
                op_snap.option_bull_count += 1
                prev = top_bull.get(opt.symbol)
                if prev is None or opt.premium > prev[0]:
                    top_bull[opt.symbol] = (opt.premium, opt.contract_label)
            elif opt.sentiment.is_bearish:
                op_snap.option_bear_dollars += opt.premium
                op_snap.option_bear_count += 1
                prev = top_bear.get(opt.symbol)
                if prev is None or opt.premium > prev[0]:
                    top_bear[opt.symbol] = (opt.premium, opt.contract_label)

        for sym, (_, lbl) in top_bull.items():
            if sym in self.snapshots:
                self.snapshots[sym].top_bull_contract = lbl
        for sym, (_, lbl) in top_bear.items():
            if sym in self.snapshots:
                self.snapshots[sym].top_bear_contract = lbl

    def _matches_filter(self, item: SharePrint | OptionPrint) -> bool:
        if self.active_ticker is not None and item.symbol != self.active_ticker:
            return False
        if self.sentiment_filter == SentimentFilter.BULLISH:
            return item.sentiment.is_bullish
        if self.sentiment_filter == SentimentFilter.BEARISH:
            return item.sentiment.is_bearish
        if self.sentiment_filter == SentimentFilter.UNUSUAL:
            return item.is_unusual
        return True

    def _tick_clock(self) -> None:
        self._render_header()

    def _render_all(self) -> None:
        self._render_header()
        self._refresh_chips()
        self._render_shares_table()
        self._render_options_table()
        self._render_default_inspector()

    def _render_header(self) -> None:
        snaps = (
            [self.snapshots[self.active_ticker]]
            if self.active_ticker and self.active_ticker in self.snapshots
            else list(self.snapshots.values())
        )
        bull_d = sum(s.share_bull_dollars + s.option_bull_dollars for s in snaps)
        bear_d = sum(s.share_bear_dollars + s.option_bear_dollars for s in snaps)
        session = MarketSession.CLOSED
        for s in snaps:
            if s.session == MarketSession.REGULAR:
                session = MarketSession.REGULAR
                break
            if s.session in (MarketSession.PRE, MarketSession.POST):
                session = s.session

        ws_live = isinstance(self.provider, YahooProvider) and self.provider.ws_connected
        self.query_one("#header-bar", HeaderPulseBar).render_status(
            provider=self.provider.name,
            ws_live=ws_live,
            session=session,
            bull_dollars=bull_d,
            bear_dollars=bear_d,
            sentiment_filter=self.sentiment_filter,
            active_ticker=self.active_ticker,
            paused=self.paused,
            queued=len(self._paused_shares) + len(self._paused_options),
            last_error=self.last_error,
        )

    def _refresh_chips(self) -> None:
        all_bull = sum(
            s.share_bull_dollars + s.option_bull_dollars for s in self.snapshots.values()
        )
        all_bear = sum(
            s.share_bear_dollars + s.option_bear_dollars for s in self.snapshots.values()
        )
        for chip in self.query(TickerChip):
            chip.set_active(chip.symbol == self.active_ticker)
            if chip.symbol is None:
                chip.refresh_all_chip(len(self.tickers), all_bull, all_bear)
            else:
                chip.refresh_snapshot(self.snapshots.get(chip.symbol))

    def _render_shares_table(self) -> None:
        table = self.query_one("#shares-table", DataTable)
        rows = [p for p in self.share_prints if self._matches_filter(p)][:160]

        bull_d = sum(p.notional for p in rows if p.sentiment.is_bullish)
        bear_d = sum(p.notional for p in rows if p.sentiment.is_bearish)
        scope = self.active_ticker or "ALL"
        hdr = Text()
        hdr.append("SHARES TAPE ", style="bold #38bdf8")
        hdr.append(f"[{scope}] ", style="#94a3b8")
        hdr.append(f"Bull {format_dollars(bull_d)} ", style="#22c55e")
        hdr.append("vs ", style="#64748b")
        hdr.append(f"Bear {format_dollars(bear_d)} ", style="#ef4444")
        hdr.append(f"({len(rows)} prints)", style="#64748b")
        self.query_one("#shares-header", Static).update(hdr)

        table.clear(columns=False)
        self._visible_shares.clear()
        for pr in rows:
            self._visible_shares[pr.id] = pr
            sym_lbl = f"{pr.symbol}*" if pr.symbol != pr.source_symbol else pr.symbol
            tag_txt = " ".join(pr.tags[:2])
            table.add_row(
                Text(format_et_time(pr.timestamp), style="#94a3b8"),
                Text(sym_lbl, style="bold #f8fafc"),
                Text(f"{pr.price:.2f}", style="#e2e8f0"),
                Text(format_count(pr.size), style="#cbd5e1"),
                Text(
                    format_dollars(pr.notional),
                    style="bold #f59e0b" if pr.is_unusual else "#e2e8f0",
                ),
                Text(pr.side.value, style=side_style(pr.side.value)),
                Text(pr.sentiment.short_label, style=sentiment_style(pr.sentiment)),
                Text(tag_txt, style="bold #f59e0b" if pr.is_unusual else "#64748b"),
                key=pr.id,
            )

    def _compute_daily_options_summary(
        self, active_ticker: str | None = None
    ) -> DailyOptionsSummary:
        """Aggregate current ET trading day Put vs Call totals for ALL or one focused ticker."""
        target_symbols = [active_ticker] if active_ticker else list(self.tickers)
        snap_days = [
            snap.daily_options.trading_day
            for s in target_symbols
            if (snap := self.snapshots.get(s)) is not None and snap.daily_options is not None
        ]
        target_day = resolve_trading_day(regular_market_day=max(snap_days) if snap_days else None)

        summaries: list[DailyOptionsSummary] = []
        fallback_syms: set[str] = set()
        for sym in target_symbols:
            snap = self.snapshots.get(sym)
            if (
                snap is not None
                and snap.daily_options is not None
                and snap.daily_options.trading_day == target_day
            ):
                summaries.append(snap.daily_options)
                continue
            fallback_syms.add(sym)

        # Fallback from in-memory option prints strictly dated on target_day (ET)
        # (used during initial cache hydration or unit tests before chain poll populates ledger)
        if fallback_syms:
            put_trades = put_contracts = call_trades = call_contracts = 0
            put_dollars = call_dollars = 0.0
            for pr in self.option_prints:
                if pr.symbol not in fallback_syms:
                    continue
                if pr.timestamp.astimezone(ET).date() != target_day:
                    continue
                if pr.contract_type == "PUT":
                    put_trades += 1
                    put_contracts += pr.size
                    put_dollars += pr.premium
                else:
                    call_trades += 1
                    call_contracts += pr.size
                    call_dollars += pr.premium
            summaries.append(
                DailyOptionsSummary(
                    trading_day=target_day,
                    put_trades=put_trades,
                    put_contracts=put_contracts,
                    put_dollars=round(put_dollars, 2),
                    call_trades=call_trades,
                    call_contracts=call_contracts,
                    call_dollars=round(call_dollars, 2),
                )
            )

        return DailyOptionsSummary.combine(summaries, default_day=target_day)

    def _render_options_table(self) -> None:
        table = self.query_one("#options-table", DataTable)
        rows = [p for p in self.option_prints if self._matches_filter(p)][:160]

        bull_d = sum(p.premium for p in rows if p.sentiment.is_bullish)
        bear_d = sum(p.premium for p in rows if p.sentiment.is_bearish)
        scope = self.active_ticker or "ALL"

        hdr = Text()
        hdr.append("OPTIONS TAPE ", style="bold #a855f7")
        hdr.append(f"[{scope}] ", style="#94a3b8")
        hdr.append(f"Bull {format_dollars(bull_d)} ", style="#22c55e")
        hdr.append("vs ", style="#64748b")
        hdr.append(f"Bear {format_dollars(bear_d)} ", style="#ef4444")
        hdr.append(f"({len(rows)} prints)", style="#64748b")
        self.query_one("#options-header", Static).update(hdr)

        day_summary = self._compute_daily_options_summary(self.active_ticker)
        self.query_one("#options-day-bar", Static).update(render_daily_puts_calls(day_summary))

        table.clear(columns=False)
        self._visible_options.clear()
        for pr in rows:
            self._visible_options[pr.id] = pr
            sym_lbl = f"{pr.symbol}*" if pr.symbol != pr.source_symbol else pr.symbol
            cp_style = "bold #38bdf8" if pr.contract_type == "CALL" else "bold #e879f9"
            vol_oi = f"{format_count(pr.volume)}/{format_count(pr.open_interest)}"
            vol_hot = pr.volume > pr.open_interest and pr.volume >= 500
            tag_map = {"WHALE": "WHL", "SWEEP": "SWP", "UNUSUAL": "UNUS"}
            tags_short = tag_map.get(pr.tags[0], pr.tags[0]) if pr.tags else ""
            table.add_row(
                Text(format_et_time(pr.timestamp), style="#94a3b8"),
                Text(sym_lbl, style="bold #f8fafc"),
                Text(pr.contract_label, style=cp_style),
                Text(f"{pr.price:.2f}", style="#e2e8f0"),
                Text(vol_oi, style="bold #f59e0b" if vol_hot else "#cbd5e1"),
                Text(
                    format_dollars(pr.premium),
                    style="bold #f59e0b" if pr.is_unusual else "#e2e8f0",
                ),
                Text(pr.side.value, style=side_style(pr.side.value)),
                Text(pr.sentiment.short_label, style=sentiment_style(pr.sentiment)),
                Text(tags_short, style="bold #f59e0b" if pr.is_unusual else "#64748b"),
                key=pr.id,
            )

    def _render_default_inspector(self) -> None:
        insp = self.query_one("#inspector", SentimentInspector)
        snap = self.snapshots.get(self.active_ticker) if self.active_ticker else None
        day_summary = self._compute_daily_options_summary(self.active_ticker)
        insp.show_ticker_summary(snap, self.active_ticker, day_summary=day_summary)

    # ---- Events & Actions ----

    def on_ticker_chip_selected(self, event: TickerChip.Selected) -> None:
        self.active_ticker = event.symbol
        self._render_all()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "add-chip-btn":
            self.action_add_ticker()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        row_key = str(event.row_key.value) if event.row_key else ""
        insp = self.query_one("#inspector", SentimentInspector)
        if event.data_table.id == "shares-table" and row_key in self._visible_shares:
            sh_pr = self._visible_shares[row_key]
            insp.show_share_print(sh_pr, self.snapshots.get(sh_pr.symbol))
        elif event.data_table.id == "options-table" and row_key in self._visible_options:
            op_pr = self._visible_options[row_key]
            insp.show_option_print(op_pr, self.snapshots.get(op_pr.symbol))

    def action_add_ticker(self) -> None:
        async def _after_add(symbols: list[str] | None) -> None:
            if not symbols:
                return
            await self.add_tickers(symbols)

        self.push_screen(AddTickerModal(self.provider.validate_symbol), _after_add)

    async def add_tickers(self, symbols: list[str]) -> list[str]:
        """Add symbols to the live watchlist, persist them, and fetch their tape."""
        updated, added = self.watchlist_store.add(symbols)
        self.tickers = updated
        if not added:
            self.notify("Ticker already on watchlist.", severity="information")
            return []

        await self._rebuild_watchlist_strip()
        self.notify(f"Added {', '.join(added)} — loading tape...", severity="information")
        if self._enable_bg:
            asyncio.create_task(self._hydrate_new_symbols(added))
        return added

    async def _hydrate_new_symbols(self, symbols: list[str]) -> None:
        try:
            snaps, _ = await self.provider.fetch_quotes(symbols, self.snapshots)
            for k, v in snaps.items():
                self.snapshots[k] = v
            sh = await self.provider.fetch_initial_shares(symbols, self.snapshots)
            op = await self.provider.fetch_options_tape(symbols, self.snapshots, initial=True)
            self._ingest_shares(sh, persist=True)
            self._ingest_options(op, persist=True)
            self._recompute_flow_metrics()
            self._render_all()
        except Exception as exc:
            self.last_error = f"Error loading {', '.join(symbols)}: {exc}"
            self._render_header()

    def action_remove_ticker(self) -> None:
        if not self.tickers:
            self.notify("Watchlist is empty.", severity="warning")
            return

        async def _after_remove(symbol: str | None) -> None:
            if not symbol:
                return
            await self.remove_ticker(symbol)

        self.push_screen(RemoveTickerModal(list(self.tickers), self.snapshots), _after_remove)

    async def remove_ticker(self, symbol: str) -> bool:
        """Remove a symbol from watchlist, persistence, and live tapes."""
        updated, removed = self.watchlist_store.remove(symbol)
        if not removed:
            return False
        self.tickers = updated
        if self.active_ticker == symbol:
            self.active_ticker = None
        self.snapshots.pop(symbol, None)
        self.share_prints = [p for p in self.share_prints if p.symbol != symbol]
        self.option_prints = [p for p in self.option_prints if p.symbol != symbol]
        self._share_ids = {p.id for p in self.share_prints}
        self._option_ids = {p.id for p in self.option_prints}
        self.storage.purge_symbol(symbol)
        await self._rebuild_watchlist_strip()
        self._recompute_flow_metrics()
        self._render_all()
        self.notify(f"Removed {symbol} from watchlist.", severity="information")
        return True

    def action_cycle_filter(self) -> None:
        idx = FILTER_ORDER.index(self.sentiment_filter)
        self.sentiment_filter = FILTER_ORDER[(idx + 1) % len(FILTER_ORDER)]
        self._render_all()

    def action_toggle_pause(self) -> None:
        self.paused = not self.paused
        if not self.paused:
            queued_sh, self._paused_shares = self._paused_shares, []
            queued_op, self._paused_options = self._paused_options, []
            if queued_sh:
                self.share_prints.extend(queued_sh)
                self.share_prints.sort(key=lambda p: p.timestamp, reverse=True)
                self.share_prints = self.share_prints[: self.settings.max_prints]
            if queued_op:
                self.option_prints.extend(queued_op)
                self.option_prints.sort(key=lambda p: (p.timestamp, p.premium), reverse=True)
                self.option_prints = self.option_prints[: self.settings.max_prints]
            self._recompute_flow_metrics()
        self._render_all()

    def action_force_refresh(self) -> None:
        if self._enable_bg:
            asyncio.create_task(self._refresh_cycle(initial=False, include_options=True))
            self.notify("Refreshing quotes & options flow...", severity="information")

    def action_zoom_shares(self) -> None:
        self.zoom_mode = "split" if self.zoom_mode == "shares" else "shares"
        self._apply_zoom()

    def action_zoom_options(self) -> None:
        self.zoom_mode = "split" if self.zoom_mode == "options" else "options"
        self._apply_zoom()

    def _apply_zoom(self) -> None:
        sh = self.query_one("#shares-pane", Vertical)
        op = self.query_one("#options-pane", Vertical)
        sh.set_class(self.zoom_mode == "options", "hidden")
        op.set_class(self.zoom_mode == "shares", "hidden")

    def action_focus_all(self) -> None:
        self.active_ticker = None
        self._render_all()

    def action_focus_idx(self, idx: int) -> None:
        if 0 <= idx < len(self.tickers):
            self.active_ticker = self.tickers[idx]
            self._render_all()

    def action_prev_ticker(self) -> None:
        order: list[str | None] = [None, *self.tickers]
        cur = order.index(self.active_ticker) if self.active_ticker in order else 0
        self.active_ticker = order[(cur - 1) % len(order)]
        self._render_all()

    def action_next_ticker(self) -> None:
        order: list[str | None] = [None, *self.tickers]
        cur = order.index(self.active_ticker) if self.active_ticker in order else 0
        self.active_ticker = order[(cur + 1) % len(order)]
        self._render_all()

    def action_show_help(self) -> None:
        self.push_screen(HelpModal())
