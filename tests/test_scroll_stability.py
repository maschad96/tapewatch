"""Regression tests guaranteeing live feed ticks never disrupt table scrolling or inspection."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest
from textual.widgets import DataTable, Static

from tapewatch.app import TapeWatchApp
from tapewatch.classifier import classify_option_print, classify_share_print
from tapewatch.config import Settings
from tapewatch.models import (
    ET,
    MarketSession,
    OptionPrint,
    SharePrint,
    TickerSnapshot,
    resolve_trading_day,
)
from tapewatch.providers.yahoo import YahooProvider


def _make_shares(prefix: str, count: int, start_sec: int = 0) -> list[SharePrint]:
    base = datetime(2026, 12, 17, 14, 35, 0, tzinfo=UTC)
    out: list[SharePrint] = []
    for i in range(count):
        ts = base + timedelta(seconds=start_sec + i)
        out.append(
            classify_share_print(
                print_id=f"{prefix}-{i}",
                symbol="SPY",
                source_symbol="SPY",
                timestamp=ts,
                price=700.0 + i * 0.01,
                size=100 + i,
                bid=699.99,
                ask=700.01,
                session=MarketSession.REGULAR,
                is_live=True,
            )
        )
    return out


def _make_options(prefix: str, count: int, start_sec: int = 0) -> list[OptionPrint]:
    base = datetime(2026, 12, 17, 14, 35, 0, tzinfo=UTC)
    out: list[OptionPrint] = []
    for i in range(count):
        ts = base + timedelta(seconds=start_sec + i)
        out.append(
            classify_option_print(
                print_id=f"{prefix}-{i}",
                symbol="SPY",
                source_symbol="SPY",
                contract_symbol=f"SPY261218C0070{i:04d}",
                contract_type="CALL",
                strike=700.0 + i,
                expiration=base.date() + timedelta(days=1),
                timestamp=ts,
                price=2.50,
                size=50,
                bid=2.45,
                ask=2.50,
                volume=500 + i,
                open_interest=200,
                today=base.date(),
                is_live=True,
            )
        )
    return out


@pytest.mark.asyncio
async def test_scrolling_is_never_yanked_when_new_prints_arrive(tmp_path: Path) -> None:
    settings = Settings(
        TAPEWATCH_WATCHLIST_PATH=tmp_path / "watchlist.json",
        TAPEWATCH_DB_PATH=tmp_path / "tape.db",
    )
    app = TapeWatchApp(
        settings=settings,
        provider=YahooProvider(),
        tickers_override=["SPY"],
        enable_background_tasks=False,
    )

    async with app.run_test(size=(168, 44)) as pilot:
        app.snapshots["SPY"] = TickerSnapshot(
            symbol="SPY", spot_symbol="SPY", tape_symbol="SPY", price=700.0
        )
        app._ingest_shares(_make_shares("init-sh", 60, start_sec=0), persist=False)
        app._ingest_options(_make_options("init-op", 60, start_sec=0), persist=False)
        app._recompute_flow_metrics()
        app._render_all(reset_scroll=True)
        await pilot.pause(0.1)

        sh_table = app.query_one("#shares-table", DataTable)
        op_table = app.query_one("#options-table", DataTable)
        assert sh_table.row_count == 60
        assert op_table.row_count == 60

        # 1. Scroll Shares down via mouse-wheel style (cursor still at 0, scroll_y = 22)
        sh_table.scroll_to(y=22, animate=False, force=True, immediate=True)
        # Scroll Options down and move cursor to row 30
        op_table.scroll_to(y=24, animate=False, force=True, immediate=True)
        op_table.move_cursor(row=30, animate=False, scroll=False)
        await pilot.pause(0.05)

        # Blast 10 brand-new prints into BOTH feeds and force multiple re-renders
        for burst in range(5):
            app._ingest_shares(
                _make_shares(f"live-sh-{burst}", 2, start_sec=100 + burst * 10), persist=False
            )
            app._ingest_options(
                _make_options(f"live-op-{burst}", 2, start_sec=100 + burst * 10), persist=False
            )
            app._recompute_flow_metrics()
            app._render_all(reset_scroll=False)
        await pilot.pause(0.1)

        # Scroll positions MUST NOT MOVE a single line while scrolled down!
        assert sh_table.scroll_y == 22
        assert op_table.scroll_y == 24
        assert op_table.cursor_row == 30
        assert app._shares_scroll_held is True
        assert app._options_scroll_held is True
        assert "HOLD (+10 new" in str(app.query_one("#shares-header", Static).render())
        assert "HOLD (+10 new" in str(app.query_one("#options-header", Static).render())

        # 2. Scrolling Shares back to top resumes live updates on Shares ONLY, leaving Options held
        sh_table.scroll_to(y=0, animate=False, force=True, immediate=True)
        app._flush_dirty_ui()
        await pilot.pause(0.1)

        assert app._shares_scroll_held is False
        assert sh_table.row_count == 70
        assert op_table.scroll_y == 24
        assert app._options_scroll_held is True

        # 3. Pressing 't' snaps everything back to top and flushes Options too
        await pilot.press("t")
        await pilot.pause(0.1)
        assert op_table.scroll_y == 0
        assert op_table.row_count == 70
        assert app._options_scroll_held is False


@pytest.mark.asyncio
async def test_unselected_ticker_is_never_evicted_by_high_volume_tickers(tmp_path: Path) -> None:
    """High-volume SPY bursts must never evict earlier day prints of quiet tickers like XTND."""
    settings = Settings(
        TAPEWATCH_WATCHLIST_PATH=tmp_path / "watchlist.json",
        TAPEWATCH_DB_PATH=tmp_path / "tape.db",
    )
    app = TapeWatchApp(
        settings=settings,
        provider=YahooProvider(),
        tickers_override=["SPY", "XTND"],
        enable_background_tasks=False,
    )

    # Keep simulated morning trades in one ET session even when pytest runs near midnight.
    today = datetime.combine(resolve_trading_day(), time(12), tzinfo=ET)
    async with app.run_test(size=(168, 44)) as pilot:
        app.snapshots["SPY"] = TickerSnapshot(
            symbol="SPY", spot_symbol="SPY", tape_symbol="SPY", price=700.0
        )
        app.snapshots["XTND"] = TickerSnapshot(
            symbol="XTND", spot_symbol="XTND", tape_symbol="XTND", price=2.65
        )

        # Ingest morning XTND prints while user has SPY focused (active_ticker="SPY")
        app.active_ticker = "SPY"
        xtnd_sh = [
            classify_share_print(
                print_id=f"xtnd-sh-{i}",
                symbol="XTND",
                source_symbol="XTND",
                timestamp=today - timedelta(minutes=120 - i),
                price=2.65,
                size=1000,
                bid=2.60,
                ask=2.65,
                session=MarketSession.REGULAR,
                is_live=True,
            )
            for i in range(15)
        ]
        xtnd_op = [
            classify_option_print(
                print_id=f"xtnd-op-{i}",
                symbol="XTND",
                source_symbol="XTND",
                contract_symbol=f"XTND261218C0000{i + 1:04d}",
                contract_type="CALL",
                strike=3.0,
                expiration=today.date() + timedelta(days=1),
                timestamp=today - timedelta(minutes=90 - i),
                price=0.50,
                size=100,
                bid=0.45,
                ask=0.50,
                volume=100,
                open_interest=50,
                today=today.date(),
                is_live=True,
            )
            for i in range(8)
        ]
        app._ingest_shares(xtnd_sh, persist=True)
        app._ingest_options(xtnd_op, persist=True)

        # Now flood 600 SPY share prints and 600 SPY option prints (more than old 400 global cap!)
        spy_sh = [
            classify_share_print(
                print_id=f"spy-sh-{i}",
                symbol="SPY",
                source_symbol="SPY",
                timestamp=today - timedelta(seconds=600 - i),
                price=700.0,
                size=100,
                bid=699.99,
                ask=700.0,
                session=MarketSession.REGULAR,
                is_live=True,
            )
            for i in range(600)
        ]
        spy_op = [
            classify_option_print(
                print_id=f"spy-op-{i}",
                symbol="SPY",
                source_symbol="SPY",
                contract_symbol=f"SPY261218C0070{i % 50:04d}",
                contract_type="CALL",
                strike=700.0,
                expiration=today.date() + timedelta(days=1),
                timestamp=today - timedelta(seconds=600 - i),
                price=2.0,
                size=10,
                bid=1.95,
                ask=2.0,
                volume=500,
                open_interest=100,
                today=today.date(),
                is_live=True,
            )
            for i in range(600)
        ]
        app._ingest_shares(spy_sh, persist=True)
        app._ingest_options(spy_op, persist=True)
        app._recompute_flow_metrics()
        app._render_all(reset_scroll=True)
        await pilot.pause(0.1)

        # ALL 600 SPY prints must be accounted for in header & snapshot (not truncated at 300!)
        assert app.snapshots["SPY"].share_bull_count == 600
        assert app.snapshots["SPY"].option_bull_count == 600
        assert "(600 · " in str(app.query_one("#shares-header", Static).render())

        # Now switch focus to XTND (hotkey 2) -> ALL 15 morning share & 8 option prints intact!
        await pilot.press("2")
        await pilot.pause(0.1)
        assert app.active_ticker == "XTND"
        assert app.query_one("#shares-table", DataTable).row_count == 15
        assert app.query_one("#options-table", DataTable).row_count == 8
        assert app.snapshots["XTND"].share_bull_count == 15
        assert app.snapshots["XTND"].option_bull_count == 8

        # And SQLite tape.db STILL retains every single XTND and SPY print of the day!
        reloaded_xtnd_sh = app.storage.load_shares(["XTND"])
        reloaded_xtnd_op = app.storage.load_options(["XTND"])
        assert len(reloaded_xtnd_sh) == 15
        assert len(reloaded_xtnd_op) == 8


@pytest.mark.asyncio
async def test_whale_filter_isolates_only_whale_prints(tmp_path: Path) -> None:
    settings = Settings(
        TAPEWATCH_WATCHLIST_PATH=tmp_path / "watchlist.json",
        TAPEWATCH_DB_PATH=tmp_path / "tape.db",
    )
    app = TapeWatchApp(
        settings=settings,
        provider=YahooProvider(),
        tickers_override=["NVDA"],
        enable_background_tasks=False,
    )
    now = datetime.now(UTC)
    async with app.run_test(size=(168, 44)) as pilot:
        app.snapshots["NVDA"] = TickerSnapshot(
            symbol="NVDA", spot_symbol="NVDA", tape_symbol="NVDA", price=130.0
        )
        # 1 WHALE share ($1.3M) + 1 BLOCK share ($390K, unusual but NOT whale)
        sh_whale = classify_share_print(
            print_id="sh-whale",
            symbol="NVDA",
            source_symbol="NVDA",
            timestamp=now,
            price=130.0,
            size=10_000,
            bid=129.95,
            ask=130.00,
            is_live=True,
        )
        sh_block = classify_share_print(
            print_id="sh-block",
            symbol="NVDA",
            source_symbol="NVDA",
            timestamp=now - timedelta(seconds=5),
            price=130.0,
            size=3_000,
            bid=129.95,
            ask=130.00,
            is_live=True,
        )
        # 1 WHALE option ($300K prem) + 1 UNUSUAL-only option ($50K prem, Vol > OI)
        op_whale = classify_option_print(
            print_id="op-whale",
            symbol="NVDA",
            source_symbol="NVDA",
            contract_symbol="NVDA261218C00130000",
            contract_type="CALL",
            strike=130.0,
            expiration=now.date() + timedelta(days=1),
            timestamp=now,
            price=3.0,
            size=1000,
            bid=2.95,
            ask=3.00,
            volume=1500,
            open_interest=500,
            today=now.date(),
            is_live=True,
        )
        op_unus = classify_option_print(
            print_id="op-unus",
            symbol="NVDA",
            source_symbol="NVDA",
            contract_symbol="NVDA261218C00135000",
            contract_type="CALL",
            strike=135.0,
            expiration=now.date() + timedelta(days=1),
            timestamp=now - timedelta(seconds=5),
            price=1.0,
            size=500,
            bid=0.95,
            ask=1.00,
            volume=800,
            open_interest=200,
            today=now.date(),
            is_live=True,
        )
        app._ingest_shares([sh_whale, sh_block], persist=False)
        app._ingest_options([op_whale, op_unus], persist=False)
        app._render_all(reset_scroll=True)
        await pilot.pause(0.05)

        assert app.query_one("#shares-table", DataTable).row_count == 2
        assert app.query_one("#options-table", DataTable).row_count == 2

        # Press 'w' -> WHALE filter isolates ONLY the 1 whale share + 1 whale option
        await pilot.press("w")
        await pilot.pause(0.05)
        assert app.query_one("#shares-table", DataTable).row_count == 1
        assert app.query_one("#options-table", DataTable).row_count == 1
        assert list(app._visible_shares.keys()) == ["sh-whale"]
        assert list(app._visible_options.keys()) == ["op-whale"]


def test_yahoo_provider_day_rollover_clears_baselines_and_seeds_captured() -> None:
    provider = YahooProvider()
    provider._prev_share_vol["SPY"] = 90_000_000
    provider._prev_opt_vol["SPY261222C00730000"] = 50_000
    provider._seeded_opt_symbols.add("SPY")

    from datetime import date

    provider.reset_for_new_day(date(2026, 12, 23))
    assert provider._prev_share_vol == {}
    assert provider._prev_opt_vol == {}
    assert provider._seeded_opt_symbols == set()

    # Seeding captured option volumes sets baseline for gapless sleep/reload reconciliation
    provider.seed_captured_option_volumes({"SPY261223C00730000": 1200})
    assert provider._prev_opt_vol["SPY261223C00730000"] == 1200
    # Lower volume never overwrites higher captured baseline
    provider.seed_captured_option_volumes({"SPY261223C00730000": 400})
    assert provider._prev_opt_vol["SPY261223C00730000"] == 1200


@pytest.mark.asyncio
async def test_infinite_scroll_back_and_start_of_day_jump(tmp_path: Path) -> None:
    settings = Settings(
        TAPEWATCH_WATCHLIST_PATH=tmp_path / "watchlist.json",
        TAPEWATCH_DB_PATH=tmp_path / "tape.db",
    )
    app = TapeWatchApp(
        settings=settings,
        provider=YahooProvider(),
        tickers_override=["SPY"],
        enable_background_tasks=False,
    )
    async with app.run_test(size=(168, 44)) as pilot:
        app.snapshots["SPY"] = TickerSnapshot(
            symbol="SPY", spot_symbol="SPY", tape_symbol="SPY", price=700.0
        )
        # Ingest 650 share prints spanning the whole day (more than TABLE_INITIAL_ROWS = 300)
        app._ingest_shares(_make_shares("day-sh", 650, start_sec=0), persist=False)
        app._ingest_options(_make_options("day-op", 650, start_sec=0), persist=False)
        app._recompute_flow_metrics()
        app._render_all(reset_scroll=True)
        await pilot.pause(0.05)

        sh_table = app.query_one("#shares-table", DataTable)
        op_table = app.query_one("#options-table", DataTable)
        assert sh_table.row_count == 300
        assert op_table.row_count == 300

        # Scrolling near the bottom of Shares auto-appends older prints without resetting scroll_y
        sh_table.scroll_to(y=260, animate=False, force=True, immediate=True)
        before_y = sh_table.scroll_y
        assert before_y >= 250
        app._flush_dirty_ui()
        await pilot.pause(0.05)
        assert sh_table.row_count == 650
        assert sh_table.scroll_y == before_y

        # Pressing 'e' expands Options all the way to start of day and jumps to bottom
        await pilot.press("e")
        await pilot.pause(0.05)
        assert op_table.row_count == 650
        assert op_table.scroll_y > 300

        # Pressing 't' snaps both panes cleanly back to live top (row 0, 300-row live window)
        await pilot.press("t")
        await pilot.pause(0.05)
        assert sh_table.scroll_y == 0
        assert op_table.scroll_y == 0
        assert sh_table.row_count == 300
        assert op_table.row_count == 300
