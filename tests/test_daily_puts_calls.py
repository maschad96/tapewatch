"""Tests for current trading day Put vs Call dollar totals, trade counts, and TUI rendering."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from textual.widgets import Static

from tapewatch.app import TapeWatchApp
from tapewatch.classifier import classify_option_print
from tapewatch.config import Settings
from tapewatch.models import (
    ET,
    DailyOptionsLedger,
    DailyOptionsSummary,
    MarketSession,
    TickerSnapshot,
    resolve_trading_day,
)
from tapewatch.providers.yahoo import YahooProvider, _extract_active_price
from tapewatch.widgets import render_daily_puts_calls


def test_premarket_change_compares_against_prior_regular_close() -> None:
    # Yahoo during PRE sets regularMarketPrice to yesterday's close (2.49) and
    # regularMarketPreviousClose to two sessions ago (2.87).
    q = {
        "regularMarketPrice": 2.49,
        "regularMarketPreviousClose": 2.87,
        "preMarketPrice": 2.70,
    }
    px, chg, pct = _extract_active_price(q, MarketSession.PRE)
    assert px == pytest.approx(2.70)
    assert chg == pytest.approx(0.21)
    assert pct == pytest.approx(8.4337, rel=1e-3)


def test_resolve_trading_day_weekday_and_weekend() -> None:
    # Thursday 08:05 ET (pre-market) -> strictly Thursday
    thu_pre = datetime(2026, 12, 17, 8, 5, tzinfo=ET).astimezone(UTC)
    assert resolve_trading_day(thu_pre, regular_market_day=date(2026, 12, 16)) == date(2026, 12, 17)

    # Thursday 16:45 ET (post-market) -> still Thursday
    thu_post = datetime(2026, 12, 17, 16, 45, tzinfo=ET).astimezone(UTC)
    assert resolve_trading_day(thu_post, regular_market_day=date(2026, 12, 17)) == date(
        2026, 12, 17
    )

    # Saturday -> Friday (or holiday-adjusted regular_market_day)
    sat = datetime(2026, 12, 19, 12, 0, tzinfo=ET).astimezone(UTC)
    assert resolve_trading_day(sat) == date(2026, 12, 18)
    assert resolve_trading_day(sat, regular_market_day=date(2026, 12, 17)) == date(2026, 12, 17)


def test_daily_options_ledger_filters_strictly_and_avoids_double_counting() -> None:
    ledger = DailyOptionsLedger()
    today = date(2026, 12, 17)
    yesterday = date(2026, 12, 16)
    stale = date(2026, 12, 11)

    # Stale contract from last week -> ignored completely
    ledger.record_contract(
        symbol="SPY",
        contract_symbol="SPY_OLD",
        contract_type="PUT",
        trade_day=stale,
        trading_day=today,
        volume=5000,
        price=10.0,
        prev_session_day=yesterday,
    )
    # Yesterday contract -> goes ONLY to prev_session reference, NOT today's totals
    ledger.record_contract(
        symbol="SPY",
        contract_symbol="SPY_YEST",
        contract_type="PUT",
        trade_day=yesterday,
        trading_day=today,
        volume=1000,
        price=5.0,
        prev_session_day=yesterday,
    )
    pre_summary = ledger.summary_for("SPY", today)
    assert pre_summary.put_trades == 0
    assert pre_summary.put_dollars == 0.0
    assert pre_summary.prev_day == yesterday
    assert pre_summary.prev_put_trades == 1
    assert pre_summary.prev_put_dollars == 500_000.0

    # First sight of today's call and put contracts
    ledger.record_contract(
        symbol="SPY",
        contract_symbol="SPY_C1",
        contract_type="CALL",
        trade_day=today,
        trading_day=today,
        volume=1000,
        price=4.0,
    )
    ledger.record_contract(
        symbol="SPY",
        contract_symbol="SPY_P1",
        contract_type="PUT",
        trade_day=today,
        trading_day=today,
        volume=500,
        price=2.0,
    )
    # Polling the exact same volume again MUST NOT double count
    ledger.record_contract(
        symbol="SPY",
        contract_symbol="SPY_C1",
        contract_type="CALL",
        trade_day=today,
        trading_day=today,
        volume=1000,
        price=4.5,
    )
    # Intraday live volume delta (+250 contracts @ $4.40) -> +1 trade and +$110,000 ONLY
    ledger.record_contract(
        symbol="SPY",
        contract_symbol="SPY_C1",
        contract_type="CALL",
        trade_day=today,
        trading_day=today,
        volume=1250,
        price=4.4,
    )

    s = ledger.summary_for("SPY", today)
    assert s.call_trades == 2
    assert s.call_contracts == 1250
    assert s.call_dollars == pytest.approx(1000 * 4.0 * 100.0 + 250 * 4.4 * 100.0)
    assert s.put_trades == 1
    assert s.put_contracts == 500
    assert s.put_dollars == pytest.approx(500 * 2.0 * 100.0)

    # Automatic reset when trading date rolls over to next day
    next_day = date(2026, 12, 18)
    rolled = ledger.summary_for("SPY", next_day)
    assert rolled.trading_day == next_day
    assert rolled.call_trades == 0
    assert rolled.put_trades == 0
    assert rolled.call_dollars == 0.0
    assert rolled.put_dollars == 0.0


def test_render_daily_puts_calls_formatting() -> None:
    active = DailyOptionsSummary(
        trading_day=date(2026, 12, 17),
        put_trades=600,
        put_dollars=150_000_000.0,
        call_trades=500,
        call_dollars=1_800_000_000.0,
    )
    rendered = render_daily_puts_calls(active).plain
    assert "DAY 12/17" in rendered
    assert "Puts: 600 trades $150.0M" in rendered
    assert "Calls: 500 trades $1.8B" in rendered

    pre = DailyOptionsSummary(
        trading_day=date(2026, 12, 17),
        prev_day=date(2026, 12, 16),
        prev_put_trades=2101,
        prev_put_dollars=1_500_000_000.0,
        prev_call_trades=2406,
        prev_call_dollars=431_100_000.0,
    )
    pre_rendered = render_daily_puts_calls(pre).plain
    assert "12/17 PRE " in pre_rendered
    assert "Puts: 0 $0" in pre_rendered
    assert "Calls: 0 $0" in pre_rendered
    assert "12/16: P 2.1K $1.5B / C 2.4K $431.1M" in pre_rendered
    assert len(pre_rendered) <= 78


@pytest.mark.asyncio
async def test_tui_displays_current_day_puts_vs_calls_per_scope(tmp_path: Path) -> None:
    settings = Settings(
        TAPEWATCH_WATCHLIST_PATH=tmp_path / "watchlist.json",
        TAPEWATCH_DB_PATH=tmp_path / "tape.db",
    )
    provider = YahooProvider()
    app = TapeWatchApp(
        settings=settings,
        provider=provider,
        tickers_override=["SPY", "NVDA"],
        enable_background_tasks=False,
    )

    today = resolve_trading_day()
    yesterday = today - timedelta(days=1)

    async with app.run_test(size=(168, 44)) as pilot:
        # Inject current-day summaries on SPY and NVDA
        app.snapshots["SPY"] = TickerSnapshot(
            symbol="SPY",
            spot_symbol="SPY",
            tape_symbol="SPY",
            price=695.0,
            daily_options=DailyOptionsSummary(
                trading_day=today,
                put_trades=400,
                put_dollars=100_000_000.0,
                call_trades=300,
                call_dollars=1_200_000_000.0,
            ),
        )
        app.snapshots["NVDA"] = TickerSnapshot(
            symbol="NVDA",
            spot_symbol="NVDA",
            tape_symbol="NVDA",
            price=125.0,
            daily_options=DailyOptionsSummary(
                trading_day=today,
                put_trades=200,
                put_dollars=50_000_000.0,
                call_trades=200,
                call_dollars=600_000_000.0,
            ),
        )

        # Also add a stale yesterday print to verify fallback/display never leaks prior day
        stale_pr = classify_option_print(
            print_id="stale-opt-1",
            symbol="SPY",
            source_symbol="SPY",
            contract_symbol="SPY_STALE",
            contract_type="PUT",
            strike=690.0,
            expiration=today + timedelta(days=2),
            timestamp=datetime.combine(yesterday, datetime.min.time(), tzinfo=ET).replace(hour=15),
            price=5.0,
            size=9999,
            bid=4.9,
            ask=5.1,
            volume=9999,
            open_interest=1000,
            today=today,
        )
        app._ingest_options([stale_pr], persist=False)
        app._render_all()
        await pilot.pause(0.1)

        day_bar = app.query_one("#options-day-bar", Static)
        all_txt = str(day_bar.render())
        assert "Puts: 600 trades $150.0M" in all_txt
        assert "Calls: 500 trades $1.8B" in all_txt

        # Focus NVDA (hotkey 2) -> bar immediately scopes to NVDA only
        await pilot.press("2")
        await pilot.pause(0.1)
        assert app.active_ticker == "NVDA"
        nvda_txt = str(day_bar.render())
        assert "Puts: 200 trades $50.0M" in nvda_txt
        assert "Calls: 200 trades $600.0M" in nvda_txt

        # Back to ALL (hotkey 0)
        await pilot.press("0")
        await pilot.pause(0.1)
        assert "Puts: 600 trades $150.0M" in str(day_bar.render())
