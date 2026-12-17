"""Regression tests guaranteeing live feed ticks never disrupt table scrolling or inspection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from textual.widgets import DataTable, Static

from tapewatch.app import TapeWatchApp
from tapewatch.classifier import classify_option_print, classify_share_print
from tapewatch.config import Settings
from tapewatch.models import MarketSession, OptionPrint, SharePrint, TickerSnapshot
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
