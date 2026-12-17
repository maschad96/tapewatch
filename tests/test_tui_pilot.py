"""Headless Textual Pilot E2E tests including live add/remove ticker & visual screenshot."""

from __future__ import annotations

from pathlib import Path

import pytest
from textual.widgets import DataTable, Input

from tapewatch.app import TapeWatchApp
from tapewatch.config import DEFAULT_TICKERS, Settings
from tapewatch.models import SentimentFilter
from tapewatch.providers.yahoo import YahooProvider


@pytest.mark.asyncio
async def test_tui_live_e2e_add_remove_filter_and_screenshot(tmp_path: Path) -> None:
    settings = Settings(
        TAPEWATCH_WATCHLIST_PATH=tmp_path / "watchlist.json",
        TAPEWATCH_DB_PATH=tmp_path / "tape.db",
    )
    provider = YahooProvider()
    app = TapeWatchApp(
        settings=settings,
        provider=provider,
        enable_background_tasks=False,
    )

    async with app.run_test(size=(168, 44)) as pilot:
        # Load real live data for all 8 default tickers
        await app._refresh_cycle(initial=True, include_options=True)
        await pilot.pause(0.2)

        sh_table = app.query_one("#shares-table", DataTable)
        op_table = app.query_one("#options-table", DataTable)
        assert sh_table.row_count > 0, "Shares tape should render live prints"
        assert op_table.row_count > 0, "Options tape should render live flow"
        assert app.tickers == list(DEFAULT_TICKERS)

        # Save rendered live TUI SVG screenshot for visual inspection
        shot_path = tmp_path / "tapewatch_live.svg"
        app.save_screenshot(str(shot_path))
        assert shot_path.exists() and shot_path.stat().st_size > 2000

        # Test focus on single ticker (4 -> NVDA) and back to ALL (0)
        await pilot.press("4")
        await pilot.pause(0.1)
        assert app.active_ticker == "NVDA"
        await pilot.press("0")
        await pilot.pause(0.1)
        assert app.active_ticker is None

        # Test sentiment filter cycling (ALL -> BULLISH -> BEARISH -> UNUSUAL -> WHALE -> ALL)
        await pilot.press("f")
        assert app.sentiment_filter == SentimentFilter.BULLISH
        await pilot.press("f")
        assert app.sentiment_filter == SentimentFilter.BEARISH
        await pilot.press("f")
        assert app.sentiment_filter == SentimentFilter.UNUSUAL
        await pilot.press("f")
        assert app.sentiment_filter == SentimentFilter.WHALE
        await pilot.press("f")
        assert app.sentiment_filter == SentimentFilter.ALL

        # Test direct 'w' Whale toggle
        await pilot.press("w")
        assert app.sentiment_filter == SentimentFilter.WHALE
        await pilot.press("w")
        assert app.sentiment_filter == SentimentFilter.ALL

        # Test zoom toggles (s -> shares only, s -> split, o -> options only, o -> split)
        await pilot.press("s")
        assert app.zoom_mode == "shares"
        await pilot.press("s")
        assert app.zoom_mode == "split"
        await pilot.press("o")
        assert app.zoom_mode == "options"
        await pilot.press("o")
        assert app.zoom_mode == "split"

        # Test pause / resume
        await pilot.press("p")
        assert app.paused is True
        await pilot.press("p")
        assert app.paused is False

        # Test Add Ticker modal live validation & persistence (add AMD)
        await pilot.press("a")
        await pilot.pause(0.1)
        inp = app.screen.query_one("#ticker-input", Input)
        inp.value = "AMD"
        await pilot.press("enter")
        # Wait for live Yahoo validation of AMD
        for _ in range(30):
            await pilot.pause(0.2)
            if "AMD" in app.tickers:
                break
        assert "AMD" in app.tickers
        assert "AMD" in app.watchlist_store.load()

        # Test Remove Ticker modal & persistence (remove AMD)
        await app.remove_ticker("AMD")
        await pilot.pause(0.1)
        assert "AMD" not in app.tickers
        assert "AMD" not in app.watchlist_store.load()

        # Test Help / Legend modal opens and closes cleanly
        await pilot.press("?")
        await pilot.pause(0.1)
        await pilot.press("escape")
        await pilot.pause(0.1)
