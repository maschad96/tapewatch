"""End-to-end Textual controls with temporary recordings and a synthetic options chain."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from test_terminal_design import _app, _option, _share
from textual.widgets import DataTable, Input, Select, Static

from tapewatch.charts import FlowScreen, GammaScreen, HeatmapScreen
from tapewatch.filters import FiltersModal
from tapewatch.models import ET, ActivityKind, SentimentFilter, TickerSnapshot, resolve_trading_day
from tapewatch.replay_view import ReplayScreen
from tapewatch.scanner import Moneyness, OptionFilters
from tapewatch.scanner_views import AlertsScreen, ContractScreen, HotScreen
from tapewatch.widgets import ChainDataTable, TapeDataTable, TickerChip


def captured_at() -> datetime:
    return datetime.combine(resolve_trading_day(), time(0, 0), tzinfo=ET).astimezone(UTC)


async def test_hot_table_filters_and_drill_keep_live_cursor(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(135, 35)) as pilot:
        stamp = captured_at()
        events = [
            _option(i, i * 25).model_copy(
                update={"timestamp": stamp + timedelta(seconds=i), "dte": 2, "tags": ("ATM",)}
            )
            for i in (1, 2, 3)
        ]
        hist = _option(10, 2000).model_copy(
            update={
                "activity": ActivityKind.BACKFILL,
                "tags": (),
                "is_live": False,
                "timestamp": stamp,
            }
        )
        app._ingest_options([*events, hist], persist=True, scan=False)
        app._ingest_shares([_share(1)], persist=False)
        app._render_all()
        assert not app.alerts.history
        options = app.query_one("#options-table", TapeDataTable)
        assert options.get_cell("o10", "Kind").plain.strip() == "HIST"
        assert "updates" in str(app.query_one("#options-day-bar", Static).render())
        options.focus()
        options.move_cursor(row=2, animate=False)
        await pilot.press("h", "t")
        await pilot.pause()
        hot = app.screen
        assert isinstance(hot, HotScreen)
        assert hot.grid.has_focus and hot.grid.row_count == 1
        assert hot.ranked[0].repeats == 3
        assert hot.ranked[0].windows[5].contracts == 150
        await pilot.press("1", "3")
        assert hot.window == 15
        await pilot.press("enter")
        await pilot.pause()
        drill = app.screen
        assert isinstance(drill, ContractScreen) and drill.grid.row_count == 4
        assert drill.items[0] == events[-1]
        await pilot.press("escape", "escape")
        assert options.cursor_row == 2 and options.has_focus
        await pilot.press("i")
        modal = app.screen
        assert isinstance(modal, FiltersModal)
        modal.query_one("#min-premium", Input).value = "nan"
        await pilot.press("enter")
        assert app.screen is modal
        modal.query_one("#min-premium", Input).value = "10000"
        modal.query_one("#min-dte", Input).value = "2"
        modal.query_one("#max-dte", Input).value = "2"
        modal.query_one("#volume-oi", Input).value = "0.35"
        modal.query_one("#signal", Select).value = SentimentFilter.BULLISH
        modal.query_one("#moneyness", Select).value = Moneyness.ATM
        await pilot.press("enter")
        assert app.option_filters == OptionFilters(10000, 2, 2, Moneyness.ATM, 0.35)
        assert app.sentiment_filter == SentimentFilter.BULLISH
        assert options.row_count == 1
        assert "o3" in app._visible_options
        assert "V/OI" in str(app.query_one("#options-header", Static).render())
        await pilot.press("i", "ctrl+r")
        assert app.option_filters == OptionFilters()
        assert options.row_count == 4 and app.sentiment_filter.value == "ALL"
        await pilot.press("i", "9", "escape")
        assert app.option_filters == OptionFilters()


async def test_alerts_are_opt_in_and_never_fire_for_hydration_or_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desktop = AsyncMock(return_value=True)
    monkeypatch.setattr("tapewatch.app.send_desktop", desktop)
    monkeypatch.setattr("tapewatch.app.desktop_command", lambda body: ["fixture"])
    app = _app(tmp_path)
    async with app.run_test(size=(110, 27)) as pilot:
        app._ingest_options([_option(-1, 2000)], persist=False)
        app._ingest_options([_option(-2, 2000)], persist=True, scan=False)
        assert not app.alerts.history and not app.desktop_enabled
        await pilot.press("b", "space", "escape")
        assert app.desktop_enabled
        app._ingest_options([_option(-3, 2000)], persist=True)
        app._ingest_options([_option(-3, 2000)], persist=True)
        await pilot.pause()
        assert len(app.alerts.history) == 1 and app.alerts.unread == 1
        desktop.assert_awaited_once()
        await pilot.press("b")
        alerts = app.screen
        assert isinstance(alerts, AlertsScreen) and alerts.grid.row_count == 1
        assert app.alerts.unread == 0
        await pilot.press("enter")
        await pilot.pause()
        drill = app.screen
        assert isinstance(drill, ContractScreen) and len(drill.items) == 3
        await pilot.press("escape", "escape")
        before = app.storage.load_options()
        await pilot.press("z")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ReplayScreen) and screen.playback
        await pilot.press("space", "2")
        assert screen.playback.paused and screen.playback.speed == 5
        await pilot.press("3", "end")
        assert screen.playback.finished and screen.playback.speed == 20
        await pilot.press("home", "1")
        assert not screen.playback.finished and screen.playback.speed == 1
        await pilot.press("right")
        assert screen.playback.count == 2
        await pilot.press("escape")
        assert before == app.storage.load_options()
        assert len(app.alerts.history) == 1
        desktop.assert_awaited_once()


async def test_chain_put_call_history_uses_storage_and_exact_symbols(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(152, 35)) as pilot:
        await pilot.press("c")
        await pilot.pause()
        calls, strikes, puts = app.query(ChainDataTable)
        idx = strikes.cursor_row
        row = app._chain_row_meta[app._chain_row_order[idx]][2]
        assert row and row.put and row.call
        put = _option(1, 30).model_copy(
            update={"contract_symbol": row.put.contract_symbol, "contract_type": "PUT"}
        )
        call = _option(2, 50).model_copy(update={"contract_symbol": row.call.contract_symbol})
        app.storage.save_options(
            [put, call, put.model_copy(update={"symbol": "NVDA", "id": "other"})]
        )
        app._ingest_options([call], persist=False)
        puts.focus()
        await pilot.press("enter")
        await pilot.pause()
        history = app.screen
        assert isinstance(history, ContractScreen)
        assert history.items == [put]
        await pilot.press("tab")
        await pilot.pause()
        assert history.items == [call]
        await pilot.press("escape")
        assert app.chain_mode and puts.has_focus and calls.cursor_row == idx
        await pilot.press("g")
        await pilot.pause()
        gamma = app.screen
        assert isinstance(gamma, GammaScreen) and gamma.grid.row_count == 81
        assert "Gross leaders" in str(gamma.summary.render())
        await pilot.press("full_stop")
        await pilot.pause()
        assert gamma.expiration == app.chain_expirations[1]
        await pilot.press("escape")
        assert puts.has_focus and app.chain_active_exp == app.chain_expirations[0]


async def test_chart_heat_divergence_and_day_selection(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(110, 30)) as pilot:
        stamp = captured_at()
        app.snapshots["SPY"] = TickerSnapshot(
            symbol="SPY", spot_symbol="SPY", tape_symbol="SPY", price=100
        )
        sh = _share(-1).model_copy(update={"timestamp": stamp})
        op = _option(1, 10).model_copy(update={"timestamp": stamp})
        app._ingest_shares([sh], persist=True)
        app._ingest_options([op], persist=True)
        app.storage.save_options(
            [op.model_copy(update={"timestamp": stamp - timedelta(days=1), "id": "old"})]
        )
        app._sync_stats_to_snapshots()
        app._render_all()
        assert "≠" in str(list(app.query(TickerChip))[1].border_title)
        await pilot.press("v")
        await pilot.pause()
        chart = app.screen
        assert isinstance(chart, FlowScreen) and chart.grid.row_count == 4
        assert chart.grid.get_row_at(1)[1].plain == "99.00"
        assert "diverge" in str(chart.summary.render())
        await pilot.press("]")
        await pilot.pause()
        assert chart.symbol == "NVDA" and chart.grid.row_count == 0
        await pilot.press("escape", "k")
        await pilot.pause()
        heat = app.screen
        assert isinstance(heat, HeatmapScreen) and heat.grid.row_count == 1
        assert " on " in str(heat.grid.get_row_at(0)[2].style)
        await pilot.press("escape", "z")
        await pilot.pause()
        replay = app.screen
        assert isinstance(replay, ReplayScreen) and replay.playback
        assert len(replay.playback.events) == 2
        await pilot.press("comma")
        await pilot.pause()
        assert replay.playback and len(replay.playback.events) == 1
        assert replay.playback.events[0].id == "old"


async def test_empty_screens_and_focused_ticker_do_not_capture_shortcuts(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("2")
        for key in ("h", "b", "k", "v", "z"):
            await pilot.press(key)
            await pilot.pause()
            assert app.screen.query_one(DataTable).row_count == 0
            await pilot.press("escape")
            assert len(app.screen_stack) == 1 and app.active_ticker == "NVDA"


async def test_prior_backfill_cannot_double_count_or_trigger_divergence(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(110, 30)):
        stamp = captured_at()
        app.snapshots["SPY"] = TickerSnapshot(
            symbol="SPY", spot_symbol="SPY", tape_symbol="SPY", price=100
        )
        sh = _share(-1).model_copy(update={"timestamp": stamp})
        earlier = _option(1, 100).model_copy(update={"timestamp": stamp - timedelta(hours=10)})
        snapshot = _option(2, 150).model_copy(
            update={
                "timestamp": stamp - timedelta(hours=9),
                "activity": ActivityKind.BACKFILL,
                "is_live": False,
            }
        )
        app.storage.save_options([earlier])
        app._ingest_shares([sh], persist=False)
        await app._capture_options([snapshot], initial=True)
        await app._capture_options([snapshot], initial=True)
        app._recompute_flow_metrics()
        assert not app.snapshots["SPY"].divergent
        assert not app.alerts.history
        gap, initial = app.storage.load_options()
        assert gap.activity == ActivityKind.BACKFILL
        assert initial == earlier and gap.size == 50 and gap.premium == 10000
        assert sum(op.size for op in app._scoped_options()) == 150
        assert not app.query_one("#options-table", TapeDataTable).arrivals


async def test_refresh_keeps_inspected_contract_and_strike(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(100, 24)) as pilot:
        stamp = captured_at()
        events = [
            _option(i, 20 + i).model_copy(
                update={"timestamp": stamp, "strike": 90 + i, "contract_symbol": f"SPY-{i}-CALL"}
            )
            for i in range(32)
        ]
        app._ingest_options(events, persist=True, scan=False)
        await pilot.press("h", "t")
        await pilot.pause()
        hot = app.screen
        assert isinstance(hot, HotScreen)
        hot.grid.move_cursor(row=7, animate=False)
        selected = hot.ranked[7].latest
        extra = _option(77, 2000).model_copy(
            update={"timestamp": stamp, "strike": 89, "contract_symbol": "SPY-89-NEW"}
        )
        app._ingest_options([extra], persist=True, scan=False)
        hot._rank()
        await pilot.pause()
        assert hot.ranked[hot.grid.cursor_row].latest == selected
        await pilot.press("escape", "k")
        await pilot.pause()
        heat = app.screen
        assert isinstance(heat, HeatmapScreen)
        heat.grid.move_cursor(row=13, animate=False)
        await pilot.pause()
        strike = heat.strikes[heat.grid.cursor_row]
        screen_position = heat.grid.cursor_row - heat.grid.scroll_y
        extra = extra.model_copy(
            update={"id": "new-strike", "strike": 87, "contract_symbol": "SPY-87"}
        )
        app._ingest_options([extra], persist=True, scan=False)
        await pilot.press("r")
        await pilot.pause()
        assert heat.strikes[heat.grid.cursor_row] == strike
        assert heat.grid.cursor_row - heat.grid.scroll_y == screen_position


async def test_queued_alerts_reach_desktop_in_one_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desktop = AsyncMock(return_value=True)
    monkeypatch.setattr("tapewatch.app.send_desktop", desktop)
    app = _app(tmp_path)
    async with app.run_test(size=(110, 27)) as pilot:
        app.desktop_enabled = True
        app._ingest_options([_option(-6, 2000)], persist=True)
        await pilot.pause()
        desktop.assert_awaited_once()
        app._ingest_options([_option(-5, 50), _option(-4, 50)], persist=True)
        app._ingest_options(
            [_option(-3, 2000).model_copy(update={"contract_symbol": "SPYOTHER"})], persist=True
        )
        assert len(app._pending_alerts) == 2
        desktop.assert_awaited_once()
        app._deliver_alerts()
        await pilot.pause()
        assert desktop.await_count == 2
        assert desktop.await_args is not None
        notice = desktop.await_args.args[0]
        assert "Whale" in notice and "Repeat" in notice
