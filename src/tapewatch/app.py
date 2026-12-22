"""Main Tapewatch Textual application with dual Shares & Options live tapes."""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical
from textual.widgets import Button, DataTable, Footer, Static

from tapewatch.classifier import (
    classify_leg_quote_side,
    format_count,
    format_dollars,
    format_trade_count,
)
from tapewatch.config import Settings, WatchlistStore
from tapewatch.models import (
    ET,
    DailyOptionsSummary,
    MarketSession,
    OptionChainLeg,
    OptionChainRow,
    OptionChainSnapshot,
    OptionPrint,
    SentimentFilter,
    SharePrint,
    TickerSnapshot,
    TradeSide,
    resolve_trading_day,
)
from tapewatch.providers import DataProvider, YahooProvider, build_provider
from tapewatch.storage import TapeStorage
from tapewatch.widgets import (
    AddTickerModal,
    ChainDataTable,
    ExpiryActionPill,
    ExpiryPill,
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
    SentimentFilter.WHALE,
)
TABLE_INITIAL_ROWS = 300
TABLE_PAGE_STEP = 500
TABLE_MAX_EXPANDED_ROWS = 5000
SLEEP_GAP_SECONDS = 90.0
CHAIN_STRIKE_WINDOWS: tuple[int | None, ...] = (15, 30, None)


@dataclass
class _SymbolFlowStats:
    """O(1) incrementally maintained current-trading-day flow stats per symbol."""

    share_bull_dollars: float = 0.0
    share_bear_dollars: float = 0.0
    share_bull_count: int = 0
    share_bear_count: int = 0
    option_bull_dollars: float = 0.0
    option_bear_dollars: float = 0.0
    option_call_dollars: float = 0.0
    option_put_dollars: float = 0.0
    option_bull_count: int = 0
    option_bear_count: int = 0
    top_bull_prem: float = 0.0
    top_bull_contract: str = ""
    top_bear_prem: float = 0.0
    top_bear_contract: str = ""


class TapeWatchApp(App[None]):
    """Real-time Shares & Options Tape TUI with Bullish/Bearish order-flow analysis."""

    CSS_PATH = "styles.tcss"
    TITLE = "Tapewatch"

    BINDINGS = [
        Binding("a", "add_ticker", "Add Ticker"),
        Binding("x", "remove_ticker", "Remove Ticker"),
        Binding("d", "remove_ticker", "Remove", show=False),
        Binding("f", "cycle_filter", "Filter"),
        Binding("w", "toggle_whale_filter", "Whale"),
        Binding("p", "toggle_pause", "Pause"),
        Binding("r", "force_refresh", "Refresh"),
        Binding("s", "zoom_shares", "Zoom Shares"),
        Binding("o", "zoom_options", "Zoom Options"),
        Binding("c", "toggle_chain", "Chain"),
        Binding("escape", "exit_chain", "Back", show=False),
        Binding("space", "toggle_chain_expiry", "Toggle Exp", show=False),
        Binding("plus", "chain_expand_all", "Expand All", show=False),
        Binding("equals_sign", "chain_expand_all", "Expand All", show=False),
        Binding("minus", "chain_collapse_all", "Collapse All", show=False),
        Binding("n", "chain_solo_expiry", "One Exp", show=False),
        Binding("comma", "prev_expiration", "Prev Exp", show=False),
        Binding("less_than_sign", "prev_expiration", "Prev Exp", show=False),
        Binding("full_stop", "next_expiration", "Next Exp", show=False),
        Binding("greater_than_sign", "next_expiration", "Next Exp", show=False),
        Binding("m", "cycle_chain_strikes", "Strikes", show=False),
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
        Binding("t", "scroll_top", "Top", show=False),
        Binding("home", "scroll_top", "Top", show=False),
        Binding("e", "scroll_oldest", "Start of Day", show=False),
        Binding("end", "scroll_oldest", "Start of Day", show=False),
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
        self._shares_by_sym: dict[str, list[SharePrint]] = {}
        self._options_by_sym: dict[str, list[OptionPrint]] = {}
        self._flow_stats: dict[str, _SymbolFlowStats] = {}
        # Per-contract today flow breakdown: contract_symbol -> [ask_vol, bid_vol, mid_vol]
        self._contract_flow: dict[str, list[int]] = {}
        self._share_ids: set[str] = set()
        self._option_ids: set[str] = set()
        self._active_day: date = resolve_trading_day()
        self._last_poll_wall: float = time.time()
        self._paused_shares: list[SharePrint] = []
        self._paused_options: list[OptionPrint] = []
        self._pending_db_shares: list[SharePrint] = []
        self._pending_db_options: list[OptionPrint] = []
        self._db_flush_lock = asyncio.Lock()
        self._visible_shares: dict[str, SharePrint] = {}
        self._visible_options: dict[str, OptionPrint] = {}
        self._rendered_share_keys: list[str] = []
        self._rendered_option_keys: list[str] = []
        self._shares_display_limit: int = TABLE_INITIAL_ROWS
        self._options_display_limit: int = TABLE_INITIAL_ROWS
        self._shares_scroll_held: bool = False
        self._options_scroll_held: bool = False
        self._dirty_ui: bool = False
        self._dirty_metrics: bool = False
        self._inspected_item: tuple[Literal["share", "option"], str] | None = None

        self.active_ticker: str | None = None  # None = ALL watched tickers
        self.sentiment_filter: SentimentFilter = SentimentFilter.ALL
        self.paused: bool = False
        self.zoom_mode: Literal["split", "shares", "options"] = "split"
        self.chain_mode: bool = False
        self.chain_zoom: Literal["split", "calls", "puts"] = "split"
        self.chain_symbol: str | None = None
        self.chain_expirations: list[date] = []
        self.chain_snapshots: dict[date, OptionChainSnapshot] = {}
        self.chain_expanded: set[date] = set()
        self.chain_loading_exps: set[date] = set()
        self.chain_active_exp: date | None = None
        self.chain_strike_window: int | None = CHAIN_STRIKE_WINDOWS[0]
        self._chain_row_meta: dict[
            str, tuple[Literal["exp", "strike"], date, OptionChainRow | None]
        ] = {}
        self._chain_row_order: list[str] = []
        self._chain_gen: int = 0
        self._chain_refresh_cursor: int = 0
        self._syncing_chain_scroll: bool = False
        self._chain_expiry_bar_sym: str | None = None
        self._chain_expiry_bar_exps: tuple[date, ...] = ()
        self._chain_loading: bool = False
        self.last_error: str = ""
        self._bg_tasks: list[asyncio.Task[None]] = []

    @property
    def chain_expiration(self) -> date | None:
        if self.chain_active_exp is not None:
            return self.chain_active_exp
        if self.chain_expanded:
            return min(self.chain_expanded)
        return self.chain_expirations[0] if self.chain_expirations else None

    @chain_expiration.setter
    def chain_expiration(self, val: date | None) -> None:
        self.chain_active_exp = val

    @property
    def chain_snapshot(self) -> OptionChainSnapshot | None:
        if self.chain_active_exp is not None and self.chain_active_exp in self.chain_snapshots:
            return self.chain_snapshots[self.chain_active_exp]
        for exp in self.chain_expirations:
            if exp in self.chain_expanded and exp in self.chain_snapshots:
                return self.chain_snapshots[exp]
        for exp in self.chain_expirations:
            if exp in self.chain_snapshots:
                return self.chain_snapshots[exp]
        return None

    @property
    def share_prints(self) -> list[SharePrint]:
        merged = [p for sym in self.tickers for p in self._shares_by_sym.get(sym, ())]
        merged.sort(key=lambda p: p.timestamp, reverse=True)
        return merged

    @property
    def option_prints(self) -> list[OptionPrint]:
        merged = [p for sym in self.tickers for p in self._options_by_sym.get(sym, ())]
        merged.sort(key=lambda p: (p.timestamp, p.premium), reverse=True)
        return merged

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
        with Vertical(id="chain-pane", classes="hidden"):
            yield Static("OPTIONS CHAIN", id="chain-header", classes="pane-header")
            yield Static("", id="chain-stats-bar")
            yield HorizontalScroll(id="chain-expiry-bar")
            with Horizontal(id="chain-split-container"):
                with Vertical(id="chain-calls-pane", classes="tape-pane"):
                    yield Static("CALLS CHAIN", id="chain-calls-header", classes="pane-header")
                    yield ChainDataTable(
                        id="chain-calls-table", cursor_type="row", zebra_stripes=True
                    )
                with Vertical(id="chain-puts-pane", classes="tape-pane"):
                    yield Static("PUTS CHAIN", id="chain-puts-header", classes="pane-header")
                    yield ChainDataTable(
                        id="chain-puts-table", cursor_type="row", zebra_stripes=True
                    )
        yield SentimentInspector(id="inspector")
        yield Footer()

    async def on_mount(self) -> None:
        self._setup_tables()
        await self._rebuild_watchlist_strip()

        # Prune stale multi-day history off the UI thread and hydrate recent per-symbol today rows
        today_day = resolve_trading_day()
        self._active_day = today_day
        await asyncio.to_thread(self.storage.prune_older_than, 2)
        cached_sh, cached_op = await asyncio.to_thread(
            self._load_startup_cache, list(self.tickers), today_day
        )
        if cached_sh:
            self._ingest_shares(cached_sh, persist=False)
        if cached_op:
            self._ingest_options(cached_op, persist=False)
            # Seed already-recorded option volumes so mid-day reloads reconcile only gaps
            self.provider.seed_captured_option_volumes(self._captured_option_volumes_today())

        self._recompute_flow_metrics()
        self._render_all(reset_scroll=True)
        self.set_interval(1.0, self._tick_clock)
        self.set_interval(0.25, self._flush_dirty_ui)

        if self._enable_bg:
            self._bg_tasks.append(asyncio.create_task(self._bootstrap_and_poll()))
            self._bg_tasks.append(asyncio.create_task(self._ws_loop()))
            self._bg_tasks.append(asyncio.create_task(self._db_flush_loop()))

    def _load_startup_cache(
        self, symbols: list[str], today_day: date
    ) -> tuple[list[SharePrint], list[OptionPrint]]:
        per_sym = min(self.settings.max_prints, 2500)
        sh = self.storage.load_shares_per_symbol(symbols, per_symbol=per_sym, since_day=today_day)
        op = self.storage.load_options_per_symbol(symbols, per_symbol=per_sym, since_day=today_day)
        return sh, op

    async def _db_flush_loop(self) -> None:
        """Batch SQLite writes every 2s off the UI event loop so WAL checkpoints never block."""
        while True:
            await asyncio.sleep(2.0)
            await self._flush_pending_db()

    async def _flush_pending_db(self) -> None:
        if not self._pending_db_shares and not self._pending_db_options:
            return
        async with self._db_flush_lock:
            sh_batch, self._pending_db_shares = self._pending_db_shares, []
            op_batch, self._pending_db_options = self._pending_db_options, []
            if sh_batch:
                await asyncio.to_thread(self.storage.save_shares, sh_batch)
            if op_batch:
                await asyncio.to_thread(self.storage.save_options, op_batch)

    async def on_unmount(self) -> None:
        for task in self._bg_tasks:
            task.cancel()
        for task in self._bg_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._bg_tasks.clear()
        with contextlib.suppress(Exception):
            await self._flush_pending_db()
        with contextlib.suppress(Exception):
            await self.provider.close()
        with contextlib.suppress(Exception):
            self.storage.close()

    def _setup_tables(self) -> None:
        sh = self.query_one("#shares-table", DataTable)
        sh.add_columns("Time", "Sym", "Price", "Size", "Value", "Side", "Signal", "Tag")

        op = self.query_one("#options-table", DataTable)
        op.add_columns("Time", "Sym", "Contract", "Px", "Vol/OI", "Prem", "Side", "Signal", "Tag")

        chain_cols = (
            "Strike",
            "Last",
            "Bid",
            "Ask",
            "@Bid",
            "@Ask",
            "Vol",
            "OI",
            "Prem",
            "IV",
            "Δ",
        )
        self.query_one("#chain-calls-table", DataTable).add_columns(*chain_cols)
        self.query_one("#chain-puts-table", DataTable).add_columns(*chain_cols)
        self.watch(
            self.query_one("#chain-calls-table", DataTable),
            "scroll_y",
            self._on_calls_chain_scroll,
        )
        self.watch(
            self.query_one("#chain-puts-table", DataTable),
            "scroll_y",
            self._on_puts_chain_scroll,
        )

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
        """Full-day load + live loops with automatic sleep-wake & day-rollover reconciliation."""
        self._last_poll_wall = time.time()
        await self._refresh_cycle(initial=True, include_options=True)
        last_opt_poll = asyncio.get_running_loop().time()

        while True:
            await asyncio.sleep(self.settings.quote_interval)
            now_wall = time.time()
            wall_gap = now_wall - self._last_poll_wall
            self._last_poll_wall = now_wall

            today_day = resolve_trading_day()
            day_rolled = today_day > self._active_day
            woke_from_sleep = wall_gap > SLEEP_GAP_SECONDS

            if day_rolled:
                self._roll_trading_day_if_needed()
                await self._refresh_cycle(initial=True, include_options=True)
                last_opt_poll = asyncio.get_running_loop().time()
                continue

            if woke_from_sleep:
                self.provider.seed_captured_option_volumes(self._captured_option_volumes_today())
                await self._refresh_cycle(initial=True, include_options=True)
                last_opt_poll = asyncio.get_running_loop().time()
                self.notify(
                    "Reconciled full trading day history after sleep/gap.",
                    severity="information",
                )
                continue

            now_mono = asyncio.get_running_loop().time()
            poll_opts = (now_mono - last_opt_poll) >= self.settings.options_interval
            await self._refresh_cycle(initial=False, include_options=poll_opts)
            if poll_opts:
                last_opt_poll = now_mono

    def _captured_option_volumes_today(self) -> dict[str, int]:
        """Return max recorded cumulative volume per contract for the active trading day."""
        captured: dict[str, int] = {}
        today_day = self._active_day
        for op_list in self._options_by_sym.values():
            for pr in op_list:
                if pr.timestamp.astimezone(ET).date() != today_day:
                    continue
                prev = captured.get(pr.contract_symbol, 0)
                if pr.volume > prev:
                    captured[pr.contract_symbol] = pr.volume
        return captured

    async def _refresh_cycle(self, *, initial: bool = False, include_options: bool = True) -> None:
        if not self.tickers:
            return
        try:
            if initial:
                self.provider.seed_captured_option_volumes(self._captured_option_volumes_today())
            snaps, delta_shares = await self.provider.fetch_quotes(self.tickers, self.snapshots)
            for sym, snap in snaps.items():
                self.snapshots[sym] = snap
            if delta_shares:
                self._ingest_shares(delta_shares, persist=True)

            if initial:
                init_shares = await self.provider.fetch_initial_shares(self.tickers, self.snapshots)
                if init_shares:
                    live_minutes = {
                        (p.symbol, int(p.timestamp.timestamp()) // 60)
                        for sym in self.tickers
                        for p in self._shares_by_sym.get(sym, ())
                        if p.is_live
                    }
                    if live_minutes:
                        init_shares = [
                            p
                            for p in init_shares
                            if (p.symbol, int(p.timestamp.timestamp()) // 60) not in live_minutes
                        ]
                    if init_shares:
                        self._ingest_shares(init_shares, persist=True)

            if include_options:
                opt_prints = await self.provider.fetch_options_tape(
                    self.tickers, self.snapshots, initial=initial
                )
                if opt_prints:
                    self._ingest_options(opt_prints, persist=True)
                if self.chain_mode and self.chain_symbol:
                    await self._refresh_open_chain_expirations(force=False)

            self.last_error = ""
            self._sync_stats_to_snapshots()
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
                    prev_snap = self.snapshots.get(snap.symbol)
                    if prev_snap is not None:
                        if snap.daily_options is None and prev_snap.daily_options is not None:
                            snap = snap.model_copy(
                                update={"daily_options": prev_snap.daily_options}
                            )
                        if snap.vwap is None and prev_snap.vwap is not None:
                            snap = snap.model_copy(update={"vwap": prev_snap.vwap})
                    self.snapshots[snap.symbol] = snap
                    changed = True
                if pr is not None and pr.symbol in self.tickers:
                    self._ingest_shares([pr], persist=True)
                    changed = True
                if changed:
                    self._dirty_metrics = True
                    self._dirty_ui = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = f"Stream reconnecting: {exc}"
            self._render_header()

    def _roll_trading_day_if_needed(self) -> None:
        """Reset in-memory day buckets and provider baselines when the ET trading date advances."""
        today_day = resolve_trading_day()
        if today_day > self._active_day:
            self._active_day = today_day
            self._shares_by_sym.clear()
            self._options_by_sym.clear()
            self._flow_stats.clear()
            self._contract_flow.clear()
            self._share_ids.clear()
            self._option_ids.clear()
            self._paused_shares.clear()
            self._paused_options.clear()
            self.provider.reset_for_new_day(today_day)

    def _apply_share_to_stats(self, pr: SharePrint) -> None:
        if pr.timestamp.astimezone(ET).date() != self._active_day:
            return
        st = self._flow_stats.setdefault(pr.symbol, _SymbolFlowStats())
        if pr.sentiment.is_bullish:
            st.share_bull_dollars += pr.notional
            st.share_bull_count += 1
        elif pr.sentiment.is_bearish:
            st.share_bear_dollars += pr.notional
            st.share_bear_count += 1

    def _record_contract_flow(self, opt: OptionPrint) -> None:
        flow = self._contract_flow.get(opt.contract_symbol)
        if flow is None:
            flow = [0, 0, 0]
            self._contract_flow[opt.contract_symbol] = flow
        if opt.side in (TradeSide.AT_ASK, TradeSide.ABOVE_ASK):
            flow[0] += opt.size
        elif opt.side in (TradeSide.AT_BID, TradeSide.BELOW_BID):
            flow[1] += opt.size
        else:
            flow[2] += opt.size

    def _apply_option_to_stats(self, opt: OptionPrint) -> None:
        if opt.timestamp.astimezone(ET).date() != self._active_day:
            return
        self._record_contract_flow(opt)
        st = self._flow_stats.setdefault(opt.symbol, _SymbolFlowStats())
        if opt.contract_type == "CALL":
            st.option_call_dollars += opt.premium
        else:
            st.option_put_dollars += opt.premium
        if opt.sentiment.is_bullish:
            st.option_bull_dollars += opt.premium
            st.option_bull_count += 1
            if opt.premium > st.top_bull_prem:
                st.top_bull_prem = opt.premium
                st.top_bull_contract = opt.contract_label
        elif opt.sentiment.is_bearish:
            st.option_bear_dollars += opt.premium
            st.option_bear_count += 1
            if opt.premium > st.top_bear_prem:
                st.top_bear_prem = opt.premium
                st.top_bear_contract = opt.contract_label

    def _sync_stats_to_snapshots(self) -> None:
        """Copy O(1) incrementally maintained per-symbol flow totals onto snapshots."""
        for sym, snap in self.snapshots.items():
            st = self._flow_stats.get(sym)
            if st is None:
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
            else:
                snap.share_bull_dollars = st.share_bull_dollars
                snap.share_bear_dollars = st.share_bear_dollars
                snap.share_bull_count = st.share_bull_count
                snap.share_bear_count = st.share_bear_count
                snap.option_bull_dollars = st.option_bull_dollars
                snap.option_bear_dollars = st.option_bear_dollars
                snap.option_call_dollars = st.option_call_dollars
                snap.option_put_dollars = st.option_put_dollars
                snap.option_bull_count = st.option_bull_count
                snap.option_bear_count = st.option_bear_count
                snap.top_bull_contract = st.top_bull_contract
                snap.top_bear_contract = st.top_bear_contract

    def _store_shares_per_symbol(self, prints: list[SharePrint]) -> None:
        per_sym_cap = self.settings.max_prints
        # Fast O(1) prepend path for newest live WebSocket tick (avoids sorting 5,000 rows/tick)
        if len(prints) == 1:
            p = prints[0]
            bucket = self._shares_by_sym.setdefault(p.symbol, [])
            self._apply_share_to_stats(p)
            if not bucket or p.timestamp >= bucket[0].timestamp:
                bucket.insert(0, p)
            else:
                bucket.append(p)
                bucket.sort(key=lambda item: item.timestamp, reverse=True)
            if len(bucket) > per_sym_cap:
                old = bucket.pop()
                self._share_ids.discard(old.id)
            return

        touched: set[str] = set()
        for p in prints:
            self._shares_by_sym.setdefault(p.symbol, []).append(p)
            self._apply_share_to_stats(p)
            touched.add(p.symbol)
        for sym in touched:
            bucket = self._shares_by_sym[sym]
            bucket.sort(key=lambda item: item.timestamp, reverse=True)
            if len(bucket) > per_sym_cap:
                evicted = bucket[per_sym_cap:]
                self._shares_by_sym[sym] = bucket[:per_sym_cap]
                for old in evicted:
                    self._share_ids.discard(old.id)

    def _store_options_per_symbol(self, prints: list[OptionPrint]) -> None:
        per_sym_cap = self.settings.max_prints
        touched: set[str] = set()
        for p in prints:
            self._options_by_sym.setdefault(p.symbol, []).append(p)
            self._apply_option_to_stats(p)
            touched.add(p.symbol)
        for sym in touched:
            bucket = self._options_by_sym[sym]
            bucket.sort(key=lambda item: (item.timestamp, item.premium), reverse=True)
            if len(bucket) > per_sym_cap:
                evicted = bucket[per_sym_cap:]
                self._options_by_sym[sym] = bucket[:per_sym_cap]
                for old in evicted:
                    self._option_ids.discard(old.id)

    def _ingest_shares(self, prints: list[SharePrint], *, persist: bool) -> None:
        self._roll_trading_day_if_needed()
        fresh: list[SharePrint] = []
        for p in prints:
            if p.symbol not in self.tickers or p.id in self._share_ids:
                continue
            self._share_ids.add(p.id)
            fresh.append(p)
        if not fresh:
            return

        if persist:
            if self._enable_bg:
                self._pending_db_shares.extend(fresh)
            else:
                self.storage.save_shares(fresh)

        if self.paused:
            self._paused_shares.extend(fresh)
            return

        self._store_shares_per_symbol(fresh)

    def _ingest_options(self, prints: list[OptionPrint], *, persist: bool) -> None:
        self._roll_trading_day_if_needed()
        fresh: list[OptionPrint] = []
        for p in prints:
            if p.symbol not in self.tickers or p.id in self._option_ids:
                continue
            self._option_ids.add(p.id)
            fresh.append(p)
        if not fresh:
            return

        if persist:
            if self._enable_bg:
                self._pending_db_options.extend(fresh)
            else:
                self.storage.save_options(fresh)

        if self.paused:
            self._paused_options.extend(fresh)
            return

        self._store_options_per_symbol(fresh)

    def _recompute_flow_metrics(self) -> None:
        """Full rebuild of per-symbol flow stats (called on startup/rollover/remove/eviction)."""
        today_day = resolve_trading_day()
        self._active_day = today_day
        self._flow_stats.clear()
        self._contract_flow.clear()

        for sym, sh_list in self._shares_by_sym.items():
            day_sh = [p for p in sh_list if p.timestamp.astimezone(ET).date() == today_day]
            active_sh = day_sh if day_sh else sh_list
            st = self._flow_stats.setdefault(sym, _SymbolFlowStats())
            for pr in active_sh:
                if pr.sentiment.is_bullish:
                    st.share_bull_dollars += pr.notional
                    st.share_bull_count += 1
                elif pr.sentiment.is_bearish:
                    st.share_bear_dollars += pr.notional
                    st.share_bear_count += 1

        for sym, op_list in self._options_by_sym.items():
            day_op = [p for p in op_list if p.timestamp.astimezone(ET).date() == today_day]
            active_op = day_op if day_op else op_list
            st = self._flow_stats.setdefault(sym, _SymbolFlowStats())
            for opt in active_op:
                if day_op:
                    self._record_contract_flow(opt)
                if opt.contract_type == "CALL":
                    st.option_call_dollars += opt.premium
                else:
                    st.option_put_dollars += opt.premium
                if opt.sentiment.is_bullish:
                    st.option_bull_dollars += opt.premium
                    st.option_bull_count += 1
                    if opt.premium > st.top_bull_prem:
                        st.top_bull_prem = opt.premium
                        st.top_bull_contract = opt.contract_label
                elif opt.sentiment.is_bearish:
                    st.option_bear_dollars += opt.premium
                    st.option_bear_count += 1
                    if opt.premium > st.top_bear_prem:
                        st.top_bear_prem = opt.premium
                        st.top_bear_contract = opt.contract_label

        self._sync_stats_to_snapshots()

    def _scoped_shares(self) -> list[SharePrint]:
        if self.active_ticker is not None:
            return [
                p
                for p in self._shares_by_sym.get(self.active_ticker, ())
                if self._matches_filter(p)
            ]
        merged = [
            p
            for sym in self.tickers
            for p in self._shares_by_sym.get(sym, ())
            if self._matches_filter(p)
        ]
        merged.sort(key=lambda p: p.timestamp, reverse=True)
        return merged

    def _scoped_options(self) -> list[OptionPrint]:
        if self.active_ticker is not None:
            return [
                p
                for p in self._options_by_sym.get(self.active_ticker, ())
                if self._matches_filter(p)
            ]
        merged = [
            p
            for sym in self.tickers
            for p in self._options_by_sym.get(sym, ())
            if self._matches_filter(p)
        ]
        merged.sort(key=lambda p: (p.timestamp, p.premium), reverse=True)
        return merged

    def _matches_filter(self, item: SharePrint | OptionPrint) -> bool:
        if self.active_ticker is not None and item.symbol != self.active_ticker:
            return False
        if self.sentiment_filter == SentimentFilter.BULLISH:
            return item.sentiment.is_bullish
        if self.sentiment_filter == SentimentFilter.BEARISH:
            return item.sentiment.is_bearish
        if self.sentiment_filter == SentimentFilter.UNUSUAL:
            return item.is_unusual
        if self.sentiment_filter == SentimentFilter.WHALE:
            return item.is_whale
        return True

    def _tick_clock(self) -> None:
        if not self.is_running or len(self.screen_stack) != 1:
            return
        self._render_header()

    def _flush_dirty_ui(self) -> None:
        """Coalesce WS bursts at 4Hz, auto-load older day history on scroll, & resume at top."""
        if not self.is_running or len(self.screen_stack) != 1:
            return
        sh_table = self.query_one("#shares-table", DataTable)
        op_table = self.query_one("#options-table", DataTable)
        resumed = False

        if self._shares_scroll_held and sh_table.scroll_target_y <= 0.5:
            self._shares_scroll_held = False
            self._shares_display_limit = TABLE_INITIAL_ROWS
            resumed = True
        elif (
            sh_table.row_count > 0
            and sh_table.scroll_target_y > 0.5
            and (sh_table.scroll_target_y + max(sh_table.size.height, 20))
            >= (sh_table.row_count - 30)
        ):
            self._append_older_shares()

        if self._options_scroll_held and op_table.scroll_target_y <= 0.5:
            self._options_scroll_held = False
            self._options_display_limit = TABLE_INITIAL_ROWS
            resumed = True
        elif (
            op_table.row_count > 0
            and op_table.scroll_target_y > 0.5
            and (op_table.scroll_target_y + max(op_table.size.height, 20))
            >= (op_table.row_count - 30)
        ):
            self._append_older_options()

        if not self._dirty_ui and not resumed:
            return
        if self._dirty_metrics:
            self._sync_stats_to_snapshots()
            self._dirty_metrics = False
        self._dirty_ui = False
        self._render_all(reset_scroll=False)

    def _add_share_row(self, table: DataTable[Text], pr: SharePrint) -> None:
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

    def _add_option_row(self, table: DataTable[Text], pr: OptionPrint) -> None:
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

    def _append_older_shares(self, step: int = TABLE_PAGE_STEP) -> int:
        """Append older share prints of today to the bottom without disturbing scroll_y."""
        table = self.query_one("#shares-table", DataTable)
        if not self._rendered_share_keys or table.row_count >= TABLE_MAX_EXPANDED_ROWS:
            return 0
        all_rows = self._scoped_shares()
        rendered_set = set(self._rendered_share_keys)
        oldest_rendered = self._visible_shares.get(self._rendered_share_keys[-1])
        older = [
            p
            for p in all_rows
            if p.id not in rendered_set
            and (oldest_rendered is None or p.timestamp <= oldest_rendered.timestamp)
        ]
        if not older:
            return 0
        room = max(0, TABLE_MAX_EXPANDED_ROWS - table.row_count)
        chunk = older[: min(step, room)]
        if not chunk:
            return 0
        with table.prevent(DataTable.RowHighlighted):
            for pr in chunk:
                self._add_share_row(table, pr)
                self._rendered_share_keys.append(pr.id)
        self._shares_display_limit = len(self._rendered_share_keys)
        return len(chunk)

    def _append_older_options(self, step: int = TABLE_PAGE_STEP) -> int:
        """Append older option prints of today to the bottom without disturbing scroll_y."""
        table = self.query_one("#options-table", DataTable)
        if not self._rendered_option_keys or table.row_count >= TABLE_MAX_EXPANDED_ROWS:
            return 0
        all_rows = self._scoped_options()
        rendered_set = set(self._rendered_option_keys)
        oldest_rendered = self._visible_options.get(self._rendered_option_keys[-1])
        older = [
            p
            for p in all_rows
            if p.id not in rendered_set
            and (oldest_rendered is None or p.timestamp <= oldest_rendered.timestamp)
        ]
        if not older:
            return 0
        room = max(0, TABLE_MAX_EXPANDED_ROWS - table.row_count)
        chunk = older[: min(step, room)]
        if not chunk:
            return 0
        with table.prevent(DataTable.RowHighlighted):
            for pr in chunk:
                self._add_option_row(table, pr)
                self._rendered_option_keys.append(pr.id)
        self._options_display_limit = len(self._rendered_option_keys)
        return len(chunk)

    def _render_all(self, *, reset_scroll: bool = False) -> None:
        if reset_scroll:
            self._shares_display_limit = TABLE_INITIAL_ROWS
            self._options_display_limit = TABLE_INITIAL_ROWS
        self._render_header()
        self._refresh_chips()
        self._render_shares_table(reset_scroll=reset_scroll)
        self._render_options_table(reset_scroll=reset_scroll)
        self._render_inspector()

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

    def _scoped_shares_view(
        self, limit: int
    ) -> tuple[list[SharePrint], int, float, float, datetime | None, datetime | None]:
        """Return (top_rows, total_count, bull_d, bear_d, earliest_ts, latest_ts) fast."""
        syms = [self.active_ticker] if self.active_ticker is not None else list(self.tickers)

        if self.sentiment_filter == SentimentFilter.ALL:
            total_count = 0
            earliest: datetime | None = None
            latest: datetime | None = None
            candidates: list[SharePrint] = []
            for sym in syms:
                bucket = self._shares_by_sym.get(sym)
                if not bucket:
                    continue
                total_count += len(bucket)
                if latest is None or bucket[0].timestamp > latest:
                    latest = bucket[0].timestamp
                if earliest is None or bucket[-1].timestamp < earliest:
                    earliest = bucket[-1].timestamp
                candidates.extend(bucket[:limit])
            if len(syms) == 1:
                top_rows = candidates[:limit]
            else:
                top_rows = heapq.nlargest(limit, candidates, key=lambda p: p.timestamp)
            bull_d = sum(
                self._flow_stats[s].share_bull_dollars for s in syms if s in self._flow_stats
            )
            bear_d = sum(
                self._flow_stats[s].share_bear_dollars for s in syms if s in self._flow_stats
            )
            return top_rows, total_count, bull_d, bear_d, earliest, latest

        all_rows = self._scoped_shares()
        bull_d = sum(p.notional for p in all_rows if p.sentiment.is_bullish)
        bear_d = sum(p.notional for p in all_rows if p.sentiment.is_bearish)
        earliest = all_rows[-1].timestamp if all_rows else None
        latest = all_rows[0].timestamp if all_rows else None
        return all_rows[:limit], len(all_rows), bull_d, bear_d, earliest, latest

    def _scoped_options_view(
        self, limit: int
    ) -> tuple[list[OptionPrint], int, float, float, datetime | None, datetime | None]:
        """Return (top_rows, total_count, bull_d, bear_d, earliest_ts, latest_ts) fast."""
        syms = [self.active_ticker] if self.active_ticker is not None else list(self.tickers)

        if self.sentiment_filter == SentimentFilter.ALL:
            total_count = 0
            earliest: datetime | None = None
            latest: datetime | None = None
            candidates: list[OptionPrint] = []
            for sym in syms:
                bucket = self._options_by_sym.get(sym)
                if not bucket:
                    continue
                total_count += len(bucket)
                if latest is None or bucket[0].timestamp > latest:
                    latest = bucket[0].timestamp
                if earliest is None or bucket[-1].timestamp < earliest:
                    earliest = bucket[-1].timestamp
                candidates.extend(bucket[:limit])
            if len(syms) == 1:
                top_rows = candidates[:limit]
            else:
                top_rows = heapq.nlargest(limit, candidates, key=lambda p: (p.timestamp, p.premium))
            bull_d = sum(
                self._flow_stats[s].option_bull_dollars for s in syms if s in self._flow_stats
            )
            bear_d = sum(
                self._flow_stats[s].option_bear_dollars for s in syms if s in self._flow_stats
            )
            return top_rows, total_count, bull_d, bear_d, earliest, latest

        all_rows = self._scoped_options()
        bull_d = sum(p.premium for p in all_rows if p.sentiment.is_bullish)
        bear_d = sum(p.premium for p in all_rows if p.sentiment.is_bearish)
        earliest = all_rows[-1].timestamp if all_rows else None
        latest = all_rows[0].timestamp if all_rows else None
        return all_rows[:limit], len(all_rows), bull_d, bear_d, earliest, latest

    def _render_shares_table(self, *, reset_scroll: bool = False) -> None:
        table = self.query_one("#shares-table", DataTable)
        rows, total_count, bull_d, bear_d, earliest, latest = self._scoped_shares_view(
            self._shares_display_limit
        )
        new_keys = [p.id for p in rows]
        scope = self.active_ticker or "ALL"
        span_txt = (
            f"{format_et_time(earliest)[:5]}-{format_et_time(latest)[:5]}"
            if earliest is not None and latest is not None and total_count >= 2
            else ""
        )

        # If user has scrolled down inside Shares Tape, freeze its rows so scrolling never jumps
        is_scrolled_down = not reset_scroll and table.scroll_target_y > 0.5
        if is_scrolled_down:
            self._shares_scroll_held = True
            rendered_set = set(self._rendered_share_keys)
            pending_new = sum(1 for k in new_keys if k not in rendered_set)
            hdr = Text()
            hdr.append("SHARES TAPE ", style="bold #38bdf8")
            hdr.append(f"[{scope}] ", style="#94a3b8")
            hdr.append(f"Bull {format_dollars(bull_d)} ", style="#22c55e")
            hdr.append("vs ", style="#64748b")
            hdr.append(f"Bear {format_dollars(bear_d)} ", style="#ef4444")
            if pending_new > 0:
                hdr.append(f"⏸ HOLD (+{pending_new} new · ↑ top)", style="bold #f59e0b")
            else:
                hdr.append("⏸ SCROLL HOLD (↑ top)", style="#f59e0b")
            self.query_one("#shares-header", Static).update(hdr)
            return

        self._shares_scroll_held = False
        hdr = Text()
        hdr.append("SHARES TAPE ", style="bold #38bdf8")
        hdr.append(f"[{scope}] ", style="#94a3b8")
        hdr.append(f"Bull {format_dollars(bull_d)} ", style="#22c55e")
        hdr.append("vs ", style="#64748b")
        hdr.append(f"Bear {format_dollars(bear_d)} ", style="#ef4444")
        count_lbl = (
            f"({format_trade_count(total_count)} · {span_txt})"
            if span_txt
            else f"({format_trade_count(total_count)} prints)"
        )
        hdr.append(count_lbl, style="#64748b")
        self.query_one("#shares-header", Static).update(hdr)

        # Skip rebuilding table completely when visible rows did not change
        if not reset_scroll and new_keys == self._rendered_share_keys:
            return

        selected_key: str | None = None
        if (
            not reset_scroll
            and self._rendered_share_keys
            and 0 < table.cursor_row < len(self._rendered_share_keys)
        ):
            selected_key = self._rendered_share_keys[table.cursor_row]

        with table.prevent(DataTable.RowHighlighted):
            table.clear(columns=False)
            self._visible_shares.clear()
            for pr in rows:
                self._add_share_row(table, pr)
            self._rendered_share_keys = new_keys
            if reset_scroll:
                if new_keys:
                    table.move_cursor(row=0, animate=False, scroll=False)
                table.scroll_to(y=0, animate=False, force=True, immediate=True)
            elif selected_key and selected_key in new_keys:
                new_idx = new_keys.index(selected_key)
                max_visible = max(1, table.size.height - 2)
                if new_idx < max_visible:
                    table.move_cursor(row=new_idx, animate=False, scroll=False)
                table.scroll_to(y=0, animate=False, force=True, immediate=True)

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
            for sym in fallback_syms:
                for pr in self._options_by_sym.get(sym, ()):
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

    def _render_options_table(self, *, reset_scroll: bool = False) -> None:
        table = self.query_one("#options-table", DataTable)
        rows, total_count, bull_d, bear_d, earliest, latest = self._scoped_options_view(
            self._options_display_limit
        )
        new_keys = [p.id for p in rows]
        scope = self.active_ticker or "ALL"
        span_txt = (
            f"{format_et_time(earliest)[:5]}-{format_et_time(latest)[:5]}"
            if earliest is not None and latest is not None and total_count >= 2
            else ""
        )

        # Always keep the Current Trading Day Puts vs Calls bar live even while scrolling!
        day_summary = self._compute_daily_options_summary(self.active_ticker)
        self.query_one("#options-day-bar", Static).update(render_daily_puts_calls(day_summary))

        # Freeze Options table rows while user is scrolled down so scrolling never jumps
        is_scrolled_down = not reset_scroll and table.scroll_target_y > 0.5
        if is_scrolled_down:
            self._options_scroll_held = True
            rendered_set = set(self._rendered_option_keys)
            pending_new = sum(1 for k in new_keys if k not in rendered_set)
            hdr = Text()
            hdr.append("OPTIONS TAPE ", style="bold #a855f7")
            hdr.append(f"[{scope}] ", style="#94a3b8")
            hdr.append(f"Bull {format_dollars(bull_d)} ", style="#22c55e")
            hdr.append("vs ", style="#64748b")
            hdr.append(f"Bear {format_dollars(bear_d)} ", style="#ef4444")
            if pending_new > 0:
                hdr.append(f"⏸ HOLD (+{pending_new} new · ↑ top)", style="bold #f59e0b")
            else:
                hdr.append("⏸ SCROLL HOLD (↑ top)", style="#f59e0b")
            self.query_one("#options-header", Static).update(hdr)
            return

        self._options_scroll_held = False
        hdr = Text()
        hdr.append("OPTIONS TAPE ", style="bold #a855f7")
        hdr.append(f"[{scope}] ", style="#94a3b8")
        hdr.append(f"Bull {format_dollars(bull_d)} ", style="#22c55e")
        hdr.append("vs ", style="#64748b")
        hdr.append(f"Bear {format_dollars(bear_d)} ", style="#ef4444")
        count_lbl = (
            f"({format_trade_count(total_count)} · {span_txt})"
            if span_txt
            else f"({format_trade_count(total_count)} prints)"
        )
        hdr.append(count_lbl, style="#64748b")
        self.query_one("#options-header", Static).update(hdr)

        # Skip rebuilding table completely when visible rows did not change
        if not reset_scroll and new_keys == self._rendered_option_keys:
            return

        selected_key: str | None = None
        if (
            not reset_scroll
            and self._rendered_option_keys
            and 0 < table.cursor_row < len(self._rendered_option_keys)
        ):
            selected_key = self._rendered_option_keys[table.cursor_row]

        with table.prevent(DataTable.RowHighlighted):
            table.clear(columns=False)
            self._visible_options.clear()
            for pr in rows:
                self._add_option_row(table, pr)
            self._rendered_option_keys = new_keys
            if reset_scroll:
                if new_keys:
                    table.move_cursor(row=0, animate=False, scroll=False)
                table.scroll_to(y=0, animate=False, force=True, immediate=True)
            elif selected_key and selected_key in new_keys:
                new_idx = new_keys.index(selected_key)
                max_visible = max(1, table.size.height - 2)
                if new_idx < max_visible:
                    table.move_cursor(row=new_idx, animate=False, scroll=False)
                table.scroll_to(y=0, animate=False, force=True, immediate=True)

    def _render_inspector(self) -> None:
        insp = self.query_one("#inspector", SentimentInspector)
        if self.chain_mode and self.chain_expirations:
            focused_tbl = self._active_chain_table()
            if 0 <= focused_tbl.cursor_row < len(self._chain_row_order):
                rkey = self._chain_row_order[focused_tbl.cursor_row]
                meta = self._chain_row_meta.get(rkey)
                if meta is not None:
                    meta_kind, exp, row = meta
                    if meta_kind == "strike" and row is not None and exp in self.chain_snapshots:
                        self._show_chain_row_in_inspector(self.chain_snapshots[exp], row)
                        return
                    self._show_chain_expiry_in_inspector(exp)
                    return
        if self._inspected_item is not None:
            kind, key = self._inspected_item
            if kind == "share" and key in self._visible_shares:
                sh_pr = self._visible_shares[key]
                insp.show_share_print(sh_pr, self.snapshots.get(sh_pr.symbol))
                return
            if kind == "option" and key in self._visible_options:
                op_pr = self._visible_options[key]
                insp.show_option_print(op_pr, self.snapshots.get(op_pr.symbol))
                return
            self._inspected_item = None
        snap = self.snapshots.get(self.active_ticker) if self.active_ticker else None
        day_summary = self._compute_daily_options_summary(self.active_ticker)
        insp.show_ticker_summary(snap, self.active_ticker, day_summary=day_summary)

    # ---- Live Options Chain View (Split CALLS | PUTS Multi-Expiry Accordion) ----

    def _active_chain_table(self) -> DataTable[Text]:
        puts_tbl = self.query_one("#chain-puts-table", ChainDataTable)
        calls_tbl = self.query_one("#chain-calls-table", ChainDataTable)
        if self.chain_zoom == "puts" or self.focused is puts_tbl:
            return puts_tbl
        return calls_tbl

    def _on_calls_chain_scroll(self, y: float) -> None:
        if not self.chain_mode or self._syncing_chain_scroll:
            return
        puts_tbl = self.query_one("#chain-puts-table", DataTable)
        if abs(puts_tbl.scroll_y - y) > 0.01:
            self._syncing_chain_scroll = True
            try:
                puts_tbl.scroll_to(y=y, animate=False, force=True, immediate=True)
            finally:
                self._syncing_chain_scroll = False

    def _on_puts_chain_scroll(self, y: float) -> None:
        if not self.chain_mode or self._syncing_chain_scroll:
            return
        calls_tbl = self.query_one("#chain-calls-table", DataTable)
        if abs(calls_tbl.scroll_y - y) > 0.01:
            self._syncing_chain_scroll = True
            try:
                calls_tbl.scroll_to(y=y, animate=False, force=True, immediate=True)
            finally:
                self._syncing_chain_scroll = False

    def _reset_chain_for_symbol(self, symbol: str) -> int:
        self._chain_gen += 1
        self.chain_symbol = symbol
        self.chain_expirations = []
        self.chain_snapshots.clear()
        self.chain_expanded.clear()
        self.chain_loading_exps.clear()
        self.chain_active_exp = None
        self._chain_row_meta.clear()
        self._chain_row_order.clear()
        self._chain_refresh_cursor = 0
        return self._chain_gen

    def _leg_ask_bid_volumes(self, leg: OptionChainLeg | None) -> tuple[int, int]:
        """Return (ask_contracts, bid_contracts) for a contract today."""
        if leg is None or leg.volume <= 0:
            return 0, 0
        flow = self._contract_flow.get(leg.contract_symbol)
        ask_v = flow[0] if flow is not None else 0
        bid_v = flow[1] if flow is not None else 0
        mid_v = flow[2] if flow is not None else 0
        recorded = ask_v + bid_v + mid_v
        if leg.volume > recorded:
            rem = leg.volume - recorded
            side = classify_leg_quote_side(leg.last, leg.bid, leg.ask)
            if side == "ASK":
                ask_v += rem
            elif side == "BID":
                bid_v += rem
        return ask_v, bid_v

    def _chain_ask_bid_totals(self, chain: OptionChainSnapshot) -> tuple[int, int, int, int]:
        """Return (call_ask, call_bid, put_ask, put_bid) across one expiration snapshot."""
        c_ask = c_bid = p_ask = p_bid = 0
        for r in chain.rows:
            ca, cb = self._leg_ask_bid_volumes(r.call)
            pa, pb = self._leg_ask_bid_volumes(r.put)
            c_ask += ca
            c_bid += cb
            p_ask += pa
            p_bid += pb
        return c_ask, c_bid, p_ask, p_bid

    def _show_chain_row_in_inspector(
        self, chain: OptionChainSnapshot, row: OptionChainRow
    ) -> None:
        self.query_one("#inspector", SentimentInspector).show_chain_row(
            chain,
            row,
            call_ask_bid=self._leg_ask_bid_volumes(row.call),
            put_ask_bid=self._leg_ask_bid_volumes(row.put),
        )

    def _show_chain_expiry_in_inspector(self, exp: date) -> None:
        sym = self.chain_symbol or ""
        today_et = resolve_trading_day()
        dte = max(0, (exp - today_et).days)
        chain = self.chain_snapshots.get(exp)
        c_ab = (0, 0)
        p_ab = (0, 0)
        if chain is not None:
            ca, cb, pa, pb = self._chain_ask_bid_totals(chain)
            c_ab = (ca, cb)
            p_ab = (pa, pb)
        self.query_one("#inspector", SentimentInspector).show_chain_expiry(
            symbol=sym,
            expiration=exp,
            dte=dte,
            expanded=exp in self.chain_expanded,
            loading=exp in self.chain_loading_exps,
            chain=chain,
            call_ask_bid=c_ab,
            put_ask_bid=p_ab,
        )

    def _resolve_chain_symbol(self) -> str | None:
        if self.active_ticker and self.active_ticker in self.tickers:
            return self.active_ticker
        if self.chain_symbol and self.chain_symbol in self.tickers:
            return self.chain_symbol
        if "SPY" in self.tickers:
            return "SPY"
        return self.tickers[0] if self.tickers else None

    def _apply_chain_visibility(self) -> None:
        tapes = self.query_one("#tapes-container", Horizontal)
        chain_pane = self.query_one("#chain-pane", Vertical)
        tapes.set_class(self.chain_mode, "hidden")
        chain_pane.set_class(not self.chain_mode, "hidden")
        self._apply_chain_zoom()

    def _apply_chain_zoom(self) -> None:
        calls_p = self.query_one("#chain-calls-pane", Vertical)
        puts_p = self.query_one("#chain-puts-pane", Vertical)
        calls_p.set_class(self.chain_zoom == "puts", "hidden")
        puts_p.set_class(self.chain_zoom == "calls", "hidden")

    async def _rebuild_expiry_bar(self) -> None:
        """Mount clickable bulk buttons (+All, -None, 1 Solo) and one pill per expiration."""
        bar = self.query_one("#chain-expiry-bar", HorizontalScroll)
        exps_tuple = tuple(self.chain_expirations)
        if (
            self._chain_expiry_bar_sym == self.chain_symbol
            and self._chain_expiry_bar_exps == exps_tuple
        ):
            self._refresh_expiry_pills()
            return

        await bar.remove_children()
        self._chain_expiry_bar_sym = self.chain_symbol
        self._chain_expiry_bar_exps = exps_tuple
        if not self.chain_expirations:
            return

        today_et = resolve_trading_day()
        await bar.mount(ExpiryActionPill("all", "+All"))
        await bar.mount(ExpiryActionPill("none", "-None"))
        await bar.mount(ExpiryActionPill("solo", "1 Solo"))
        for exp in self.chain_expirations:
            dte = max(0, (exp - today_et).days)
            pill = ExpiryPill(exp, dte, today_et.year)
            pill.set_state(
                expanded=exp in self.chain_expanded,
                loading=exp in self.chain_loading_exps,
                active=exp == self.chain_active_exp,
            )
            await bar.mount(pill)

    def _refresh_expiry_pills(self) -> None:
        for pill in self.query("#chain-expiry-bar ExpiryPill"):
            if isinstance(pill, ExpiryPill):
                pill.set_state(
                    expanded=pill.expiration in self.chain_expanded,
                    loading=pill.expiration in self.chain_loading_exps,
                    active=pill.expiration == self.chain_active_exp,
                )

    async def _load_chain_initial(self, symbol: str) -> None:
        """Load initial nearest expiration and full list of available expirations for symbol."""
        gen = self._reset_chain_for_symbol(symbol)
        self._chain_loading = True
        self._render_chain_loading(symbol, None)
        await self._rebuild_expiry_bar()
        try:
            snap = self.snapshots.get(symbol)
            chain = await self.provider.fetch_option_chain(
                symbol, expiration=None, snapshot=snap
            )
        except Exception as exc:
            if gen != self._chain_gen:
                return
            self._chain_loading = False
            self.last_error = f"Chain error ({symbol}): {exc}"
            self._render_header()
            self._render_chain_empty(symbol, f"Could not load options chain: {exc}")
            return

        if gen != self._chain_gen or not self.chain_mode or self.chain_symbol != symbol:
            return
        self._chain_loading = False
        if chain is None:
            self._render_chain_empty(symbol, f"No listed options chain found for {symbol}.")
            return

        self.chain_expirations = list(chain.expirations)
        self.chain_snapshots[chain.expiration] = chain
        self.chain_expanded = {chain.expiration}
        self.chain_active_exp = chain.expiration
        await self._rebuild_expiry_bar()
        self._render_chain_pane(focus_exp=chain.expiration, center_atm=True)

    async def _fetch_chain_expirations(
        self,
        symbol: str,
        expirations: list[date],
        *,
        gen: int,
        focus_exp: date | None = None,
        center_atm: bool = False,
        focus_row_key: str | None = None,
        show_loading: bool = True,
    ) -> None:
        """Fetch one or many expirations in parallel and merge cleanly into chain_snapshots."""
        if not expirations or gen != self._chain_gen:
            return
        if show_loading:
            self.chain_loading_exps.update(expirations)
            self._refresh_expiry_pills()
            self._render_chain_pane()

        snap = self.snapshots.get(symbol)

        async def _one(exp_d: date) -> OptionChainSnapshot | None:
            try:
                return await self.provider.fetch_option_chain(
                    symbol, expiration=exp_d, snapshot=snap
                )
            except Exception:
                return None

        results = await asyncio.gather(*(_one(e) for e in expirations))
        if gen != self._chain_gen or not self.chain_mode or self.chain_symbol != symbol:
            return

        exp_list_changed = False
        for exp_d, ch in zip(expirations, results, strict=False):
            self.chain_loading_exps.discard(exp_d)
            if ch is not None:
                self.chain_snapshots[ch.expiration] = ch
                if ch.expirations and list(ch.expirations) != self.chain_expirations:
                    self.chain_expirations = list(ch.expirations)
                    exp_list_changed = True

        if exp_list_changed:
            await self._rebuild_expiry_bar()
        else:
            self._refresh_expiry_pills()
        self._render_chain_pane(
            focus_exp=focus_exp,
            center_atm=center_atm,
            focus_row_key=focus_row_key,
        )

    async def _refresh_open_chain_expirations(self, *, force: bool = False) -> None:
        """Refresh expanded expirations without disrupting cursor or scroll position."""
        symbol = self.chain_symbol
        if not symbol:
            return
        if not self.chain_expirations:
            await self._load_chain_initial(symbol)
            return
        open_exps = [e for e in self.chain_expirations if e in self.chain_expanded]
        if not open_exps:
            target = (
                self.chain_active_exp
                if self.chain_active_exp in self.chain_expirations
                else self.chain_expirations[0]
            )
            batch = [target]
        elif force or len(open_exps) <= 6:
            batch = open_exps
        else:
            # Round-robin 6 expirations per 8s poll while always keeping the active expiry live
            picked: list[date] = []
            if self.chain_active_exp in open_exps:
                picked.append(self.chain_active_exp)
            n = len(open_exps)
            start = self._chain_refresh_cursor % n
            for offset in range(n):
                cand = open_exps[(start + offset) % n]
                if cand not in picked:
                    picked.append(cand)
                    if len(picked) >= 6:
                        break
            self._chain_refresh_cursor = (start + 5) % n
            batch = picked

        await self._fetch_chain_expirations(
            symbol, batch, gen=self._chain_gen, show_loading=force
        )

    def _toggle_chain_expiry(
        self,
        exp: date,
        *,
        scroll_to_exp: bool = False,
        anchor_banner: bool = False,
    ) -> None:
        """Expand or collapse a single expiration while keeping all other open expiries intact."""
        if not self.chain_mode or not self.chain_symbol or exp not in self.chain_expirations:
            return
        banner_key = f"exp:{exp.isoformat()}"
        self.chain_active_exp = exp
        if exp in self.chain_expanded:
            self.chain_expanded.discard(exp)
            self._refresh_expiry_pills()
            self._render_chain_pane(focus_row_key=banner_key if anchor_banner else None)
            self._show_chain_expiry_in_inspector(exp)
            return

        self.chain_expanded.add(exp)
        self._refresh_expiry_pills()
        if exp in self.chain_snapshots:
            self._render_chain_pane(
                focus_exp=exp if scroll_to_exp else None,
                center_atm=scroll_to_exp,
                focus_row_key=banner_key if (anchor_banner and not scroll_to_exp) else None,
            )
        else:
            self._render_chain_pane(
                focus_row_key=banner_key if anchor_banner else None,
            )
            asyncio.create_task(
                self._fetch_chain_expirations(
                    self.chain_symbol,
                    [exp],
                    gen=self._chain_gen,
                    focus_exp=exp if scroll_to_exp else None,
                    center_atm=scroll_to_exp,
                    focus_row_key=banner_key if (anchor_banner and not scroll_to_exp) else None,
                    show_loading=True,
                )
            )

    def _render_chain_loading(self, symbol: str, expiration: date | None) -> None:
        hdr = Text()
        hdr.append("OPTIONS CHAIN  ", style="bold #38bdf8")
        hdr.append(f"{symbol}  ", style="bold #f8fafc")
        if expiration is not None:
            hdr.append(f"Exp {expiration.strftime('%m/%d')}  ", style="#a855f7")
        hdr.append("Loading live chain...", style="bold #f59e0b")
        self.query_one("#chain-header", Static).update(hdr)

    def _render_chain_empty(self, symbol: str, msg: str) -> None:
        hdr = Text()
        hdr.append("OPTIONS CHAIN  ", style="bold #38bdf8")
        hdr.append(f"{symbol}  ", style="bold #f8fafc")
        hdr.append("  [1-9 / chips] Switch ticker   [c / Esc] Back to Tapes", style="#64748b")
        self.query_one("#chain-header", Static).update(hdr)
        self.query_one("#chain-stats-bar", Static).update(Text(msg, style="bold #f59e0b"))
        self.query_one("#chain-calls-table", DataTable).clear(columns=False)
        self.query_one("#chain-puts-table", DataTable).clear(columns=False)
        self._chain_row_meta.clear()
        self._chain_row_order.clear()

    def _render_chain_stats_bar(self, focus_exp: date | None = None) -> None:
        """Render ExpMove, MaxPain, ATM IV, Call/Put Walls & Vol/OI for the focused expiry."""
        target_exp = focus_exp or self.chain_active_exp
        chain = (
            self.chain_snapshots.get(target_exp)
            if target_exp is not None
            else None
        ) or self.chain_snapshot
        stats = Text()
        if chain is None:
            if target_exp is not None and self.chain_symbol:
                today_et = resolve_trading_day()
                dte = max(0, (target_exp - today_et).days)
                stats.append(
                    f"[{target_exp.strftime('%m/%d/%y')} · {dte}DTE]  ",
                    style="bold #a855f7",
                )
            stats.append(
                "Click any expiry pill or row (Enter/Space) to expand  ·  "
                "[+] Expand All  [-] Collapse All  [n] One Only",
                style="#94a3b8",
            )
            self.query_one("#chain-stats-bar", Static).update(stats)
            return

        exp_tag = f"{chain.expiration.strftime('%m/%d')} ({chain.dte}D)"
        stats.append(f"[{exp_tag}] ", style="bold #a855f7")
        if chain.expected_move is not None and chain.expected_move_pct is not None:
            stats.append("ExpMove ", style="#94a3b8")
            stats.append(
                f"±${chain.expected_move:.2f}(±{chain.expected_move_pct:.1f}%)  ",
                style="bold #f59e0b",
            )
        if chain.max_pain is not None:
            mp = chain.max_pain
            mp_s = f"{mp:.0f}" if mp.is_integer() else f"{mp:.1f}"
            stats.append("MaxPain ", style="#94a3b8")
            stats.append(f"${mp_s}  ", style="bold #facc15")
        if chain.atm_iv is not None:
            stats.append("IV ", style="#94a3b8")
            stats.append(f"{chain.atm_iv * 100:.1f}%  ", style="bold #e2e8f0")
        if chain.call_wall_strike is not None:
            cw_s = (
                f"{chain.call_wall_strike:.0f}"
                if chain.call_wall_strike.is_integer()
                else f"{chain.call_wall_strike:.1f}"
            )
            stats.append("CW ", style="#94a3b8")
            stats.append(f"{cw_s}C({format_count(chain.call_wall_oi)}) ", style="bold #22c55e")
        if chain.put_wall_strike is not None:
            pw_s = (
                f"{chain.put_wall_strike:.0f}"
                if chain.put_wall_strike.is_integer()
                else f"{chain.put_wall_strike:.1f}"
            )
            stats.append("PW ", style="#94a3b8")
            stats.append(f"{pw_s}P({format_count(chain.put_wall_oi)})  ", style="bold #f43f5e")

        pc_v = f"{chain.pc_vol_ratio:.2f}" if chain.pc_vol_ratio is not None else "-"
        pc_oi = f"{chain.pc_oi_ratio:.2f}" if chain.pc_oi_ratio is not None else "-"
        stats.append("Vol ", style="#64748b")
        stats.append(f"C:{format_count(chain.total_call_vol)} ", style="#38bdf8")
        stats.append(f"P:{format_count(chain.total_put_vol)} ", style="#e879f9")
        stats.append(f"({pc_v}) ", style="#94a3b8")
        stats.append("OI ", style="#64748b")
        stats.append(f"C:{format_count(chain.total_call_oi)} ", style="#38bdf8")
        stats.append(f"P:{format_count(chain.total_put_oi)} ", style="#e879f9")
        stats.append(f"({pc_oi})", style="#94a3b8")
        self.query_one("#chain-stats-bar", Static).update(stats)

    def _render_chain_pane(
        self,
        *,
        focus_exp: date | None = None,
        center_atm: bool = False,
        focus_row_key: str | None = None,
    ) -> None:
        if not self.chain_symbol or not self.chain_expirations:
            return

        primary_chain = self.chain_snapshot
        snap = self.snapshots.get(self.chain_symbol)
        if snap is not None and snap.price > 0:
            spot = snap.price
            spot_pct = snap.change_pct
            source_sym = snap.tape_symbol
        elif primary_chain is not None:
            spot = primary_chain.spot_price
            spot_pct = primary_chain.spot_change_pct
            source_sym = primary_chain.source_symbol
        else:
            spot = 0.0
            spot_pct = 0.0
            source_sym = self.chain_symbol

        n_total = len(self.chain_expirations)
        n_open = len([e for e in self.chain_expirations if e in self.chain_expanded])
        win_lbl = f"±{self.chain_strike_window}" if self.chain_strike_window else "ALL"

        # 1. Top Chain Header
        hdr = Text()
        hdr.append("OPTIONS CHAIN  ", style="bold #38bdf8")
        sym_txt = (
            f"{self.chain_symbol}* ({source_sym})"
            if self.chain_symbol != source_sym
            else self.chain_symbol
        )
        hdr.append(f"{sym_txt} ", style="bold #f8fafc")
        if spot > 0:
            hdr.append(f"${spot:,.2f} ", style="bold #e2e8f0")
            hdr.append(f"({spot_pct:+.2f}%)  ", style="#22c55e" if spot_pct >= 0 else "#ef4444")
        hdr.append("Open: ", style="#94a3b8")
        if n_open == n_total and n_total > 0:
            hdr.append(f"ALL ({n_open}/{n_total}) ", style="bold #22c55e")
        elif n_open == 1:
            only_exp = next(e for e in self.chain_expirations if e in self.chain_expanded)
            hdr.append(f"1/{n_total} ({only_exp.strftime('%m/%d')}) ", style="bold #a855f7")
        elif n_open == 0:
            hdr.append(f"0/{n_total} (collapsed) ", style="bold #f59e0b")
        else:
            hdr.append(f"{n_open}/{n_total} exps ", style="bold #a855f7")
        if self.chain_loading_exps:
            hdr.append(f"⟳{len(self.chain_loading_exps)} ", style="bold #f59e0b")
        hdr.append(
            f"[Enter/Space] Fold  [+/-] All/None  [n] Solo  [m] {win_lbl}  [s/o] C/P  [c] Tapes",
            style="#64748b",
        )
        self.query_one("#chain-header", Static).update(hdr)

        # 2. Focused expiration stats strip
        self._render_chain_stats_bar(focus_exp or self.chain_active_exp)

        # 3. Aggregate @Ask vs @Bid & Prem across all open expirations for Calls & Puts headers
        open_loaded = [
            self.chain_snapshots[e]
            for e in self.chain_expirations
            if e in self.chain_expanded and e in self.chain_snapshots
        ]
        per_exp_ab: dict[date, tuple[int, int, int, int]] = {}
        for exp_d, ch in self.chain_snapshots.items():
            per_exp_ab[exp_d] = self._chain_ask_bid_totals(ch)

        tot_c_ask = tot_c_bid = tot_p_ask = tot_p_bid = 0
        tot_c_prem = tot_p_prem = 0.0
        for ch in open_loaded:
            ca, cb, pa, pb = per_exp_ab[ch.expiration]
            tot_c_ask += ca
            tot_c_bid += cb
            tot_p_ask += pa
            tot_p_bid += pb
            tot_c_prem += ch.total_call_prem
            tot_p_prem += ch.total_put_prem

        if n_open == 0:
            scope_lbl = "0 open"
        elif n_open == 1:
            only_e = next(e for e in self.chain_expirations if e in self.chain_expanded)
            scope_lbl = only_e.strftime("%m/%d")
        elif n_open == n_total:
            scope_lbl = f"ALL {n_total} exps"
        else:
            scope_lbl = f"{n_open} exps"

        c_hdr = Text()
        c_hdr.append("CALLS ", style="bold #38bdf8")
        c_hdr.append(f"[{self.chain_symbol} · {scope_lbl}]  ", style="#94a3b8")
        if open_loaded:
            c_hdr.append(f"@Ask {format_count(tot_c_ask)} ", style="bold #22c55e")
            c_hdr.append("vs ", style="#64748b")
            c_hdr.append(f"@Bid {format_count(tot_c_bid)} ", style="bold #ef4444")
            c_hdr.append(f"· Prem {format_dollars(tot_c_prem)}", style="#94a3b8")
        else:
            c_hdr.append("Click any expiry pill or row to expand", style="#64748b")
        self.query_one("#chain-calls-header", Static).update(c_hdr)

        p_hdr = Text()
        p_hdr.append("PUTS ", style="bold #e879f9")
        p_hdr.append(f"[{self.chain_symbol} · {scope_lbl}]  ", style="#94a3b8")
        if open_loaded:
            p_hdr.append(f"@Ask {format_count(tot_p_ask)} ", style="bold #ef4444")
            p_hdr.append("vs ", style="#64748b")
            p_hdr.append(f"@Bid {format_count(tot_p_bid)} ", style="bold #22c55e")
            p_hdr.append(f"· Prem {format_dollars(tot_p_prem)}", style="#94a3b8")
        else:
            p_hdr.append("Click any expiry pill or row to expand", style="#64748b")
        self.query_one("#chain-puts-header", Static).update(p_hdr)

        # 4. Build synchronized accordion rows for BOTH Calls & Puts tables
        calls_tbl = self.query_one("#chain-calls-table", DataTable)
        puts_tbl = self.query_one("#chain-puts-table", DataTable)
        prev_y = calls_tbl.scroll_target_y
        prev_order = list(self._chain_row_order)
        sel_c_key = (
            prev_order[calls_tbl.cursor_row]
            if (0 <= calls_tbl.cursor_row < len(prev_order))
            else None
        )
        sel_p_key = (
            prev_order[puts_tbl.cursor_row]
            if (0 <= puts_tbl.cursor_row < len(prev_order))
            else None
        )
        today_et = resolve_trading_day()

        def _fmt_px(v: float | None) -> str:
            if v is None or v <= 0:
                return "-"
            return f"{v:.2f}" if v < 100 else f"{v:.1f}"

        def _fmt_cnt(v: int) -> str:
            if v >= 1_000_000:
                return f"{v / 1_000_000:.1f}M"
            if v >= 10_000:
                return f"{v / 1_000:.0f}K"
            if v >= 1_000:
                return f"{v / 1_000:.1f}K"
            return str(v)

        def _fmt_prem(v: float) -> str:
            av = abs(v)
            if av >= 1_000_000_000:
                return f"${v / 1_000_000_000:.1f}B"
            if av >= 10_000_000:
                return f"${v / 1_000_000:.0f}M"
            if av >= 1_000_000:
                return f"${v / 1_000_000:.1f}M"
            if av >= 10_000:
                return f"${v / 1_000:.0f}K"
            if av >= 1_000:
                return f"${v / 1_000:.1f}K"
            return f"${v:.0f}"

        def _fmt_iv(v: float | None) -> str:
            if v is None or v <= 0.001 or v > 10.0:
                return "-"
            return f"{v * 100:.0f}%"

        def _fmt_delta(v: float | None) -> str:
            if v is None:
                return "-"
            return f"{v:+.2f}".replace("+0.", ".").replace("-0.", "-.")

        def _exp_banner_cells(exp_d: date, *, is_call: bool) -> tuple[Text, ...]:
            is_open = exp_d in self.chain_expanded
            is_load = exp_d in self.chain_loading_exps
            dte = max(0, (exp_d - today_et).days)
            bg = " on #1c2742" if is_open else " on #131b2c"
            icon = "⟳" if is_load else ("▼" if is_open else "▸")
            exp_st = (
                "bold #f59e0b"
                if is_load
                else ("bold #c084fc" if is_open else "bold #94a3b8")
            ) + bg
            yr_str = f"'{exp_d.strftime('%y')}"
            ch = self.chain_snapshots.get(exp_d)

            if ch is None:
                dim = "#64748b" + bg
                status_txt = "LOAD" if is_load else "···"
                status_st = ("bold #f59e0b" if is_load else "#475569") + bg
                return (
                    Text(f"{icon}{exp_d.strftime('%m/%d')}", style=exp_st),
                    Text(f"{dte}D", style="#cbd5e1" + bg),
                    Text(yr_str, style=dim),
                    Text(status_txt, style=status_st),
                    Text("-", style=dim),
                    Text("-", style=dim),
                    Text("-", style=dim),
                    Text("-", style=dim),
                    Text("-", style=dim),
                    Text("-", style=dim),
                    Text(yr_str, style=dim),
                )

            ca, cb, pa, pb = per_exp_ab[exp_d]
            em_txt = (
                f"±{ch.expected_move_pct:.1f}%"
                if ch.expected_move_pct is not None
                else yr_str
            )
            if ch.max_pain is not None:
                mp = ch.max_pain
                mp_txt = f"{mp:.0f}*" if mp.is_integer() else f"{mp:.1f}*"
            else:
                mp_txt = "-"
            iv_txt = _fmt_iv(ch.atm_iv)

            if is_call:
                b_cnt, a_cnt = cb, ca
                vol_t, oi_t, prem_t = ch.total_call_vol, ch.total_call_oi, ch.total_call_prem
                b_st = ("bold #f87171" if b_cnt > 0 else "#64748b") + bg
                a_st = ("bold #4ade80" if a_cnt > 0 else "#64748b") + bg
                hdr_accent = "bold #38bdf8" + bg
            else:
                b_cnt, a_cnt = pb, pa
                vol_t, oi_t, prem_t = ch.total_put_vol, ch.total_put_oi, ch.total_put_prem
                b_st = ("bold #4ade80" if b_cnt > 0 else "#64748b") + bg
                a_st = ("bold #f87171" if a_cnt > 0 else "#64748b") + bg
                hdr_accent = "bold #e879f9" + bg

            return (
                Text(f"{icon}{exp_d.strftime('%m/%d')}", style=exp_st),
                Text(f"{dte}D", style="bold #e2e8f0" + bg),
                Text(em_txt, style="bold #f59e0b" + bg),
                Text(mp_txt, style="bold #facc15" + bg),
                Text(_fmt_cnt(b_cnt) if b_cnt > 0 else "-", style=b_st),
                Text(_fmt_cnt(a_cnt) if a_cnt > 0 else "-", style=a_st),
                Text(_fmt_cnt(vol_t), style=hdr_accent),
                Text(_fmt_cnt(oi_t), style="#cbd5e1" + bg),
                Text(_fmt_prem(prem_t) if prem_t > 0 else "-", style="bold #e2e8f0" + bg),
                Text(iv_txt, style="#cbd5e1" + bg),
                Text(yr_str, style="#94a3b8" + bg),
            )

        def _pane_row_cells(
            strike: float,
            leg: OptionChainLeg | None,
            *,
            is_call: bool,
            is_atm: bool,
            is_mp: bool,
            is_wall: bool,
        ) -> tuple[Text, ...]:
            st_num = f"{strike:.0f}" if strike.is_integer() else f"{strike:.1f}"
            if is_atm:
                st_cell = Text(f"►{st_num}◄", style="bold #090d14 on #38bdf8")
            elif is_mp:
                st_cell = Text(f"{st_num}*", style="bold #facc15")
            else:
                st_cell = Text(st_num, style="bold #f8fafc")

            if leg is None:
                dash = Text("-", style="#334155")
                return (st_cell, dash, dash, dash, dash, dash, dash, dash, dash, dash, dash)

            bg = (
                " on #102030"
                if (is_call and leg.in_the_money)
                else (" on #221226" if (not is_call and leg.in_the_money) else "")
            )
            ask_v, bid_v = self._leg_ask_bid_volumes(leg)

            if is_call:
                bid_st = ("bold #ef4444" if bid_v > ask_v and bid_v > 0 else "#f87171") + bg
                ask_st = ("bold #22c55e" if ask_v >= bid_v and ask_v > 0 else "#4ade80") + bg
            else:
                bid_st = ("bold #22c55e" if bid_v > ask_v and bid_v > 0 else "#4ade80") + bg
                ask_st = ("bold #ef4444" if ask_v >= bid_v and ask_v > 0 else "#f87171") + bg

            oi_st = (
                ("bold #22c55e" if is_call else "bold #f43f5e") if is_wall else "#94a3b8"
            ) + bg
            vol_st = ("bold #f59e0b" if leg.is_unusual else "#cbd5e1") + bg
            prem_st = ("bold #f59e0b" if leg.day_premium >= 250_000 else "#94a3b8") + bg
            iv_st = "#94a3b8" + bg
            delta_st = ("#38bdf8" if is_call else "#e879f9") + bg
            ba_st = "#cbd5e1" + bg
            last_st = ("bold #f8fafc" if leg.volume > 0 else "#94a3b8") + bg

            return (
                st_cell,
                Text(_fmt_px(leg.last), style=last_st),
                Text(_fmt_px(leg.bid), style=ba_st),
                Text(_fmt_px(leg.ask), style=ba_st),
                Text(
                    _fmt_cnt(bid_v) if bid_v > 0 else "-",
                    style=bid_st if bid_v > 0 else "#475569" + bg,
                ),
                Text(
                    _fmt_cnt(ask_v) if ask_v > 0 else "-",
                    style=ask_st if ask_v > 0 else "#475569" + bg,
                ),
                Text(_fmt_cnt(leg.volume), style=vol_st),
                Text(_fmt_cnt(leg.open_interest), style=oi_st),
                Text(_fmt_prem(leg.day_premium) if leg.volume > 0 else "-", style=prem_st),
                Text(_fmt_iv(leg.implied_volatility), style=iv_st),
                Text(_fmt_delta(leg.delta), style=delta_st),
            )

        atm_index_by_exp: dict[date, tuple[int, OptionChainSnapshot, OptionChainRow]] = {}
        banner_index_by_exp: dict[date, int] = {}

        with (
            calls_tbl.prevent(DataTable.RowHighlighted),
            puts_tbl.prevent(DataTable.RowHighlighted),
        ):
            calls_tbl.clear(columns=False)
            puts_tbl.clear(columns=False)
            self._chain_row_meta.clear()
            self._chain_row_order.clear()

            for exp_d in self.chain_expirations:
                ekey = f"exp:{exp_d.isoformat()}"
                banner_idx = len(self._chain_row_order)
                banner_index_by_exp[exp_d] = banner_idx
                self._chain_row_meta[ekey] = ("exp", exp_d, None)
                self._chain_row_order.append(ekey)
                calls_tbl.add_row(*_exp_banner_cells(exp_d, is_call=True), key=ekey)
                puts_tbl.add_row(*_exp_banner_cells(exp_d, is_call=False), key=ekey)

                if exp_d not in self.chain_expanded:
                    continue
                exp_ch = self.chain_snapshots.get(exp_d)
                if exp_ch is None or not exp_ch.rows:
                    continue

                all_rows = list(exp_ch.rows)
                atm_idx = 0
                atm_target = exp_ch.atm_strike
                if atm_target is not None:
                    atm_idx = min(
                        range(len(all_rows)),
                        key=lambda i: abs(all_rows[i].strike - atm_target),
                    )
                if (
                    self.chain_strike_window is not None
                    and len(all_rows) > self.chain_strike_window * 2
                ):
                    lo = max(0, atm_idx - self.chain_strike_window)
                    hi = min(len(all_rows), atm_idx + self.chain_strike_window + 1)
                    visible_rows = all_rows[lo:hi]
                else:
                    visible_rows = all_rows

                for r in visible_rows:
                    rkey = f"strike:{exp_d.isoformat()}:{r.strike:.4f}"
                    row_pos = len(self._chain_row_order)
                    self._chain_row_meta[rkey] = ("strike", exp_d, r)
                    self._chain_row_order.append(rkey)
                    is_atm = atm_target is not None and abs(r.strike - atm_target) < 1e-6
                    if is_atm:
                        atm_index_by_exp[exp_d] = (row_pos, exp_ch, r)
                    is_mp = exp_ch.max_pain is not None and abs(r.strike - exp_ch.max_pain) < 1e-6
                    is_cw = (
                        exp_ch.call_wall_strike is not None
                        and abs(r.strike - exp_ch.call_wall_strike) < 1e-6
                    )
                    is_pw = (
                        exp_ch.put_wall_strike is not None
                        and abs(r.strike - exp_ch.put_wall_strike) < 1e-6
                    )
                    calls_tbl.add_row(
                        *_pane_row_cells(
                            r.strike,
                            r.call,
                            is_call=True,
                            is_atm=is_atm,
                            is_mp=is_mp,
                            is_wall=is_cw,
                        ),
                        key=rkey,
                    )
                    puts_tbl.add_row(
                        *_pane_row_cells(
                            r.strike,
                            r.put,
                            is_call=False,
                            is_atm=is_atm,
                            is_mp=is_mp,
                            is_wall=is_pw,
                        ),
                        key=rkey,
                    )

            new_order = self._chain_row_order
            key_to_idx = {k: i for i, k in enumerate(new_order)}
            target_focus_exp = focus_exp or self.chain_active_exp

            if focus_row_key is not None and focus_row_key in key_to_idx:
                r_idx = key_to_idx[focus_row_key]
                for tbl in (calls_tbl, puts_tbl):
                    tbl.move_cursor(row=r_idx, animate=False, scroll=False)
                # Keep the banner visible without jumping if already on screen
                view_h = max(8, (calls_tbl.size.height or 24) - 2)
                if r_idx < prev_y or r_idx >= prev_y + view_h - 1:
                    target_y = max(0, r_idx - 2)
                else:
                    target_y = int(prev_y)
                self._syncing_chain_scroll = True
                for tbl in (calls_tbl, puts_tbl):
                    tbl.call_after_refresh(
                        tbl.scroll_to, y=target_y, animate=False, force=True, immediate=True
                    )
                self._syncing_chain_scroll = False
            elif center_atm and target_focus_exp in atm_index_by_exp:
                atm_pos, atm_ch, atm_row = atm_index_by_exp[target_focus_exp]
                half_h = max(6, (calls_tbl.size.height or 24) // 2 - 2)
                target_y = max(0, atm_pos - half_h)
                self._syncing_chain_scroll = True
                for tbl in (calls_tbl, puts_tbl):
                    tbl.move_cursor(row=atm_pos, animate=False, scroll=False)
                    tbl.call_after_refresh(
                        tbl.scroll_to, y=target_y, animate=False, force=True, immediate=True
                    )
                self._syncing_chain_scroll = False
                self._show_chain_row_in_inspector(atm_ch, atm_row)
            elif focus_exp is not None and focus_exp in banner_index_by_exp:
                b_idx = banner_index_by_exp[focus_exp]
                target_y = max(0, b_idx - 1)
                self._syncing_chain_scroll = True
                for tbl in (calls_tbl, puts_tbl):
                    tbl.move_cursor(row=b_idx, animate=False, scroll=False)
                    tbl.call_after_refresh(
                        tbl.scroll_to, y=target_y, animate=False, force=True, immediate=True
                    )
                self._syncing_chain_scroll = False
                self._show_chain_expiry_in_inspector(focus_exp)
            else:
                self._syncing_chain_scroll = True
                if sel_c_key and sel_c_key in key_to_idx:
                    calls_tbl.move_cursor(row=key_to_idx[sel_c_key], animate=False, scroll=False)
                if sel_p_key and sel_p_key in key_to_idx:
                    puts_tbl.move_cursor(row=key_to_idx[sel_p_key], animate=False, scroll=False)
                for tbl in (calls_tbl, puts_tbl):
                    tbl.scroll_to(y=prev_y, animate=False, force=True, immediate=True)
                self._syncing_chain_scroll = False

    # ---- Events & Actions ----

    def on_expiry_pill_toggled(self, event: ExpiryPill.Toggled) -> None:
        expanding = event.expiration not in self.chain_expanded
        self._toggle_chain_expiry(event.expiration, scroll_to_exp=expanding)

    def on_expiry_action_pill_triggered(self, event: ExpiryActionPill.Triggered) -> None:
        if event.action == "all":
            self.action_chain_expand_all()
        elif event.action == "none":
            self.action_chain_collapse_all()
        elif event.action == "solo":
            self.action_chain_solo_expiry()

    def on_ticker_chip_selected(self, event: TickerChip.Selected) -> None:
        self.active_ticker = event.symbol
        self._inspected_item = None
        if self.chain_mode:
            if event.symbol is None:
                self.chain_mode = False
                self._apply_chain_visibility()
                self._render_all(reset_scroll=True)
            else:
                self._render_header()
                self._refresh_chips()
                asyncio.create_task(self._load_chain_initial(event.symbol))
            return
        self._render_all(reset_scroll=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "add-chip-btn":
            self.action_add_ticker()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id not in ("chain-calls-table", "chain-puts-table"):
            return
        row_key = str(event.row_key.value) if event.row_key else ""
        meta = self._chain_row_meta.get(row_key)
        if meta is not None and meta[0] == "exp":
            self._toggle_chain_expiry(meta[1], anchor_banner=True)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        row_key = str(event.row_key.value) if event.row_key else ""
        insp = self.query_one("#inspector", SentimentInspector)
        if (
            event.data_table.id in ("chain-calls-table", "chain-puts-table")
            and row_key in self._chain_row_meta
        ):
            # Mirror cursor row horizontally onto the sibling Call/Put pane
            other_id = (
                "#chain-puts-table"
                if event.data_table.id == "chain-calls-table"
                else "#chain-calls-table"
            )
            other_tbl = self.query_one(other_id, DataTable)
            if 0 <= event.cursor_row < other_tbl.row_count:
                with other_tbl.prevent(DataTable.RowHighlighted):
                    other_tbl.move_cursor(row=event.cursor_row, animate=False, scroll=False)

            kind, exp, row = self._chain_row_meta[row_key]
            if self.chain_active_exp != exp:
                self.chain_active_exp = exp
                self._refresh_expiry_pills()
                self._render_chain_stats_bar(exp)
            if kind == "strike" and row is not None and exp in self.chain_snapshots:
                self._show_chain_row_in_inspector(self.chain_snapshots[exp], row)
            else:
                self._show_chain_expiry_in_inspector(exp)
        elif event.data_table.id == "shares-table" and row_key in self._visible_shares:
            self._inspected_item = ("share", row_key)
            sh_pr = self._visible_shares[row_key]
            insp.show_share_print(sh_pr, self.snapshots.get(sh_pr.symbol))
        elif event.data_table.id == "options-table" and row_key in self._visible_options:
            self._inspected_item = ("option", row_key)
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
        for old_sh in self._shares_by_sym.pop(symbol, ()):
            self._share_ids.discard(old_sh.id)
        for old_op in self._options_by_sym.pop(symbol, ()):
            self._option_ids.discard(old_op.id)
        self.storage.purge_symbol(symbol)
        await self._rebuild_watchlist_strip()
        self._recompute_flow_metrics()
        self._inspected_item = None
        self._render_all(reset_scroll=True)
        self.notify(f"Removed {symbol} from watchlist.", severity="information")
        return True

    def action_cycle_filter(self) -> None:
        idx = FILTER_ORDER.index(self.sentiment_filter)
        self.sentiment_filter = FILTER_ORDER[(idx + 1) % len(FILTER_ORDER)]
        self._inspected_item = None
        self._render_all(reset_scroll=True)

    def action_toggle_whale_filter(self) -> None:
        self.sentiment_filter = (
            SentimentFilter.ALL
            if self.sentiment_filter == SentimentFilter.WHALE
            else SentimentFilter.WHALE
        )
        self._inspected_item = None
        self._render_all(reset_scroll=True)

    def action_toggle_pause(self) -> None:
        self.paused = not self.paused
        if not self.paused:
            queued_sh, self._paused_shares = self._paused_shares, []
            queued_op, self._paused_options = self._paused_options, []
            if queued_sh:
                self._store_shares_per_symbol(queued_sh)
            if queued_op:
                self._store_options_per_symbol(queued_op)
            self._recompute_flow_metrics()
        self._render_all()

    def action_force_refresh(self) -> None:
        if self.chain_mode and self.chain_symbol:
            asyncio.create_task(self._refresh_open_chain_expirations(force=True))
            self.notify(
                f"Refreshing live {self.chain_symbol} options chain...", severity="information"
            )
            return
        if self._enable_bg:
            asyncio.create_task(self._refresh_cycle(initial=True, include_options=True))
            self.notify("Reconciling full day shares & options history...", severity="information")

    def action_toggle_chain(self) -> None:
        """Swap both tape panes for the live split Calls|Puts Options Chain (or swap back)."""
        if self.chain_mode:
            self.chain_mode = False
            self._apply_chain_visibility()
            self._render_all(reset_scroll=False)
            return
        sym = self._resolve_chain_symbol()
        if sym is None:
            self.notify("Add a ticker first to view its options chain.", severity="warning")
            return
        same_symbol = self.chain_symbol == sym and bool(self.chain_expirations)
        self.chain_symbol = sym
        self.chain_mode = True
        self.chain_zoom = "split"
        self._apply_chain_visibility()
        self.query_one("#chain-calls-table", DataTable).focus()
        if same_symbol:
            self._render_chain_pane()
            asyncio.create_task(self._refresh_open_chain_expirations(force=False))
        else:
            asyncio.create_task(self._load_chain_initial(sym))

    def action_exit_chain(self) -> None:
        if self.chain_mode:
            self.chain_mode = False
            self._apply_chain_visibility()
            self._render_all(reset_scroll=False)

    def action_toggle_chain_expiry(self) -> None:
        """Spacebar in Chain Mode: toggle highlighted expiry banner (or fold current section)."""
        if not self.chain_mode or not self.chain_expirations:
            return
        tbl = self._active_chain_table()
        if 0 <= tbl.cursor_row < len(self._chain_row_order):
            rkey = self._chain_row_order[tbl.cursor_row]
            meta = self._chain_row_meta.get(rkey)
            if meta is not None:
                kind, exp, _ = meta
                if kind == "exp":
                    self._toggle_chain_expiry(exp, anchor_banner=True)
                    return
                # Cursor on a strike row -> collapse its parent expiry and park on its banner
                if exp in self.chain_expanded:
                    self._toggle_chain_expiry(exp, anchor_banner=True)

    def action_chain_expand_all(self) -> None:
        """Expand ALL expirations for the current symbol, fetching any uncached ones in parallel."""
        if not self.chain_mode or not self.chain_symbol or not self.chain_expirations:
            return
        self.chain_expanded = set(self.chain_expirations)
        missing = [e for e in self.chain_expirations if e not in self.chain_snapshots]
        self._refresh_expiry_pills()
        self._render_chain_pane()
        if missing:
            self.notify(
                f"Expanding all {len(self.chain_expirations)} {self.chain_symbol} expirations...",
                severity="information",
            )
            asyncio.create_task(
                self._fetch_chain_expirations(
                    self.chain_symbol, missing, gen=self._chain_gen, show_loading=True
                )
            )

    def action_chain_collapse_all(self) -> None:
        """Collapse ALL expirations into a scannable full-expiry summary overview."""
        if not self.chain_mode or not self.chain_expirations:
            return
        self.chain_expanded.clear()
        self._refresh_expiry_pills()
        focus_key = (
            f"exp:{self.chain_active_exp.isoformat()}"
            if self.chain_active_exp in self.chain_expirations
            else f"exp:{self.chain_expirations[0].isoformat()}"
        )
        self._render_chain_pane(focus_row_key=focus_key)
        if self.chain_active_exp is not None:
            self._show_chain_expiry_in_inspector(self.chain_active_exp)

    def action_chain_solo_expiry(self) -> None:
        """Keep ONLY one expiration open (active or nearest), collapsing all others."""
        if not self.chain_mode or not self.chain_symbol or not self.chain_expirations:
            return
        target = (
            self.chain_active_exp
            if self.chain_active_exp in self.chain_expirations
            else self.chain_expirations[0]
        )
        self.chain_expanded = {target}
        self.chain_active_exp = target
        self._refresh_expiry_pills()
        if target in self.chain_snapshots:
            self._render_chain_pane(focus_exp=target, center_atm=True)
        else:
            self._render_chain_pane(focus_row_key=f"exp:{target.isoformat()}")
            asyncio.create_task(
                self._fetch_chain_expirations(
                    self.chain_symbol,
                    [target],
                    gen=self._chain_gen,
                    focus_exp=target,
                    center_atm=True,
                    show_loading=True,
                )
            )

    def _step_chain_expiration(self, delta: int) -> None:
        if not self.chain_mode or not self.chain_symbol or len(self.chain_expirations) < 2:
            return
        exps = self.chain_expirations
        cur_exp = self.chain_active_exp if self.chain_active_exp in exps else exps[0]
        nxt = exps[(exps.index(cur_exp) + delta) % len(exps)]
        self.chain_active_exp = nxt
        if len(self.chain_expanded) == 1:
            # Solo-open mode: swap the single open expiration cleanly
            self.chain_expanded = {nxt}
            self._refresh_expiry_pills()
            if nxt in self.chain_snapshots:
                self._render_chain_pane(focus_exp=nxt, center_atm=True)
            else:
                self._render_chain_pane(focus_row_key=f"exp:{nxt.isoformat()}")
                asyncio.create_task(
                    self._fetch_chain_expirations(
                        self.chain_symbol,
                        [nxt],
                        gen=self._chain_gen,
                        focus_exp=nxt,
                        center_atm=True,
                        show_loading=True,
                    )
                )
            return

        # Multi-open or all-collapsed mode: jump cursor cleanly to the prev/next expiry banner
        self._refresh_expiry_pills()
        self._render_chain_stats_bar(nxt)
        self._render_chain_pane(focus_row_key=f"exp:{nxt.isoformat()}")
        self._show_chain_expiry_in_inspector(nxt)

    def action_prev_expiration(self) -> None:
        self._step_chain_expiration(-1)

    def action_next_expiration(self) -> None:
        self._step_chain_expiration(1)

    def action_cycle_chain_strikes(self) -> None:
        if not self.chain_mode:
            return
        idx = CHAIN_STRIKE_WINDOWS.index(self.chain_strike_window)
        self.chain_strike_window = CHAIN_STRIKE_WINDOWS[(idx + 1) % len(CHAIN_STRIKE_WINDOWS)]
        self._render_chain_pane(focus_exp=self.chain_active_exp, center_atm=True)

    def action_zoom_shares(self) -> None:
        if self.chain_mode:
            self.chain_zoom = "split" if self.chain_zoom == "calls" else "calls"
            self._apply_chain_zoom()
            return
        self.zoom_mode = "split" if self.zoom_mode == "shares" else "shares"
        self._apply_zoom()

    def action_zoom_options(self) -> None:
        if self.chain_mode:
            self.chain_zoom = "split" if self.chain_zoom == "puts" else "puts"
            self._apply_chain_zoom()
            return
        self.zoom_mode = "split" if self.zoom_mode == "options" else "options"
        self._apply_zoom()

    def _apply_zoom(self) -> None:
        sh = self.query_one("#shares-pane", Vertical)
        op = self.query_one("#options-pane", Vertical)
        sh.set_class(self.zoom_mode == "options", "hidden")
        op.set_class(self.zoom_mode == "shares", "hidden")

    def action_focus_all(self) -> None:
        self.active_ticker = None
        self._inspected_item = None
        if self.chain_mode:
            self.chain_mode = False
            self._apply_chain_visibility()
        self._render_all(reset_scroll=True)

    def action_focus_idx(self, idx: int) -> None:
        if 0 <= idx < len(self.tickers):
            sym = self.tickers[idx]
            self.active_ticker = sym
            self._inspected_item = None
            if self.chain_mode:
                self._render_header()
                self._refresh_chips()
                asyncio.create_task(self._load_chain_initial(sym))
                return
            self._render_all(reset_scroll=True)

    def action_prev_ticker(self) -> None:
        if self.chain_mode and self.tickers:
            cur = self.tickers.index(self.chain_symbol) if self.chain_symbol in self.tickers else 0
            sym = self.tickers[(cur - 1) % len(self.tickers)]
            self.active_ticker = sym
            self._render_header()
            self._refresh_chips()
            asyncio.create_task(self._load_chain_initial(sym))
            return
        order: list[str | None] = [None, *self.tickers]
        cur = order.index(self.active_ticker) if self.active_ticker in order else 0
        self.active_ticker = order[(cur - 1) % len(order)]
        self._inspected_item = None
        self._render_all(reset_scroll=True)

    def action_next_ticker(self) -> None:
        if self.chain_mode and self.tickers:
            cur = self.tickers.index(self.chain_symbol) if self.chain_symbol in self.tickers else 0
            sym = self.tickers[(cur + 1) % len(self.tickers)]
            self.active_ticker = sym
            self._render_header()
            self._refresh_chips()
            asyncio.create_task(self._load_chain_initial(sym))
            return
        order: list[str | None] = [None, *self.tickers]
        cur = order.index(self.active_ticker) if self.active_ticker in order else 0
        self.active_ticker = order[(cur + 1) % len(order)]
        self._inspected_item = None
        self._render_all(reset_scroll=True)

    def action_scroll_top(self) -> None:
        """Jump tapes back to row 0 (or scroll Options Chain to first expiration)."""
        if self.chain_mode:
            for tbl in (
                self.query_one("#chain-calls-table", DataTable),
                self.query_one("#chain-puts-table", DataTable),
            ):
                if tbl.row_count > 0:
                    tbl.move_cursor(row=0, animate=False, scroll=False)
                    tbl.scroll_to(y=0, animate=False, force=True, immediate=True)
            return
        self._shares_scroll_held = False
        self._options_scroll_held = False
        self._shares_display_limit = TABLE_INITIAL_ROWS
        self._options_display_limit = TABLE_INITIAL_ROWS
        self._render_all(reset_scroll=True)

    def action_scroll_oldest(self) -> None:
        """Load full trading day history into tapes (or jump to bottom of Options Chain)."""
        if self.chain_mode:
            for tbl in (
                self.query_one("#chain-calls-table", DataTable),
                self.query_one("#chain-puts-table", DataTable),
            ):
                if tbl.row_count > 0:
                    tbl.move_cursor(row=tbl.row_count - 1, animate=False, scroll=False)
                    tbl.scroll_end(animate=False, immediate=True)
            return
        self._append_older_shares(step=TABLE_MAX_EXPANDED_ROWS)
        self._append_older_options(step=TABLE_MAX_EXPANDED_ROWS)
        sh_table = self.query_one("#shares-table", DataTable)
        op_table = self.query_one("#options-table", DataTable)
        if sh_table.row_count > 0:
            self._shares_scroll_held = True
            sh_table.call_after_refresh(sh_table.scroll_end, animate=False, immediate=True)
        if op_table.row_count > 0:
            self._options_scroll_held = True
            op_table.call_after_refresh(op_table.scroll_end, animate=False, immediate=True)
        self._render_all(reset_scroll=False)

    def action_show_help(self) -> None:
        self.push_screen(HelpModal())
