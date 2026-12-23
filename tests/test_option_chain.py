"""Unit and live E2E Pilot tests for the live Options Chain view and chain analytics."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from textual.containers import Horizontal, Vertical
from textual.widgets import DataTable, Static

from tapewatch.app import TapeWatchApp
from tapewatch.classifier import black_scholes_greeks, build_option_chain_snapshot, compute_max_pain
from tapewatch.config import Settings
from tapewatch.models import OptionChainLeg, OptionChainRow
from tapewatch.providers.yahoo import YahooProvider
from tapewatch.widgets import ExpiryActionPill, ExpiryPill


def test_small_gamma_keeps_precision_for_exposure_aggregation() -> None:
    _, gamma, _ = black_scholes_greeks(spot=100, strike=140, dte=30, iv=0.30, contract_type="CALL")
    # Rounding before multiplying by open interest would erase this exposure.
    assert gamma is not None and 0 < gamma < 0.00005
    assert gamma * 100_000 * 100**2 == pytest.approx(30_725.71, abs=0.01)


def test_black_scholes_greeks_parity_and_signs() -> None:
    c_delta, c_gamma, c_theta = black_scholes_greeks(
        spot=100.0, strike=100.0, dte=30, iv=0.30, contract_type="CALL"
    )
    p_delta, p_gamma, p_theta = black_scholes_greeks(
        spot=100.0, strike=100.0, dte=30, iv=0.30, contract_type="PUT"
    )
    assert c_delta is not None and p_delta is not None
    assert 0.50 < c_delta < 0.58
    assert -0.50 < p_delta < -0.42
    assert (c_delta - p_delta) == pytest.approx(1.0, abs=0.005)
    assert c_gamma is not None and c_gamma > 0 and c_gamma == p_gamma
    assert c_theta is not None and c_theta < 0
    assert p_theta is not None and p_theta < 0


def test_chain_analytics_max_pain_walls_and_expected_move() -> None:
    exp = date(2026, 12, 26)
    calls = [
        OptionChainLeg(
            contract_symbol="T95C",
            contract_type="CALL",
            strike=95.0,
            expiration=exp,
            last=6.0,
            bid=5.9,
            ask=6.1,
            volume=100,
            open_interest=500,
            implied_volatility=0.35,
            in_the_money=True,
        ),
        OptionChainLeg(
            contract_symbol="T100C",
            contract_type="CALL",
            strike=100.0,
            expiration=exp,
            last=2.5,
            bid=2.4,
            ask=2.6,
            volume=1500,
            open_interest=2000,
            implied_volatility=0.32,
        ),
        OptionChainLeg(
            contract_symbol="T105C",
            contract_type="CALL",
            strike=105.0,
            expiration=exp,
            last=0.8,
            bid=0.75,
            ask=0.85,
            volume=400,
            open_interest=9000,
            implied_volatility=0.30,
        ),
    ]
    puts = [
        OptionChainLeg(
            contract_symbol="T95P",
            contract_type="PUT",
            strike=95.0,
            expiration=exp,
            last=0.9,
            bid=0.85,
            ask=0.95,
            volume=300,
            open_interest=8000,
            implied_volatility=0.36,
        ),
        OptionChainLeg(
            contract_symbol="T100P",
            contract_type="PUT",
            strike=100.0,
            expiration=exp,
            last=2.3,
            bid=2.2,
            ask=2.4,
            volume=1200,
            open_interest=3000,
            implied_volatility=0.34,
        ),
        OptionChainLeg(
            contract_symbol="T105P",
            contract_type="PUT",
            strike=105.0,
            expiration=exp,
            last=5.8,
            bid=5.7,
            ask=5.9,
            volume=50,
            open_interest=400,
            implied_volatility=0.38,
            in_the_money=True,
        ),
    ]
    snap = build_option_chain_snapshot(
        symbol="TEST",
        source_symbol="TEST",
        spot_price=100.0,
        spot_change_pct=1.2,
        expiration=exp,
        expirations=[exp],
        calls=calls,
        puts=puts,
        today=date(2026, 12, 22),
    )
    assert snap.atm_strike == 100.0
    assert snap.expected_move == pytest.approx(4.80)  # 2.50 mid + 2.30 mid
    assert snap.expected_move_pct == pytest.approx(4.80)
    assert snap.atm_iv == pytest.approx(0.33)
    assert snap.call_wall_strike == 105.0
    assert snap.call_wall_oi == 9000
    assert snap.put_wall_strike == 95.0
    assert snap.put_wall_oi == 8000
    assert snap.max_pain == 100.0
    assert compute_max_pain([OptionChainRow(strike=100.0)]) is None


@pytest.mark.asyncio
async def test_live_options_chain_view_toggle_expiry_and_switch_ticker(tmp_path: Path) -> None:
    settings = Settings(
        TAPEWATCH_WATCHLIST_PATH=tmp_path / "watchlist.json",
        TAPEWATCH_DB_PATH=tmp_path / "tape.db",
    )
    app = TapeWatchApp(
        settings=settings,
        provider=YahooProvider(),
        tickers_override=["SPY", "NVDA"],
        enable_background_tasks=False,
    )

    async with app.run_test(size=(168, 44)) as pilot:
        await app._refresh_cycle(initial=True, include_options=False)
        await pilot.pause(0.1)

        # Press 'c' -> swaps both tape panes out for live SPY Options Chain (1 nearest expiry open)
        await pilot.press("c")
        for _ in range(40):
            await pilot.pause(0.15)
            if app.chain_snapshot is not None and app.chain_snapshot.symbol == "SPY":
                break

        assert app.chain_mode is True
        assert app.query_one("#tapes-container", Horizontal).has_class("hidden")
        assert not app.query_one("#chain-pane", Vertical).has_class("hidden")
        calls_table = app.query_one("#chain-calls-table", DataTable)
        puts_table = app.query_one("#chain-puts-table", DataTable)
        assert len(app.chain_expirations) >= 3
        assert len(app.chain_expanded) == 1
        one_open_rows = calls_table.row_count
        assert one_open_rows > len(app.chain_expirations) + 10
        assert puts_table.row_count == one_open_rows
        assert len(list(app.query("#chain-expiry-bar ExpiryPill"))) == len(app.chain_expirations)
        assert len(list(app.query("#chain-expiry-bar ExpiryActionPill"))) == 3
        assert "OPTIONS CHAIN" in str(app.query_one("#chain-header", Static).render())
        assert "MaxPain" in str(app.query_one("#chain-stats-bar", Static).render())
        assert "@Ask" in str(app.query_one("#chain-calls-header", Static).render())
        assert "@Bid" in str(app.query_one("#chain-calls-header", Static).render())
        assert "@Ask" in str(app.query_one("#chain-puts-header", Static).render())
        assert "@Bid" in str(app.query_one("#chain-puts-header", Static).render())

        # Expand a 2nd and 3rd expiration simultaneously ("some open") via ExpiryPill click
        second_exp = app.chain_expirations[1]
        third_exp = app.chain_expirations[2]
        pills = [p for p in app.query("#chain-expiry-bar ExpiryPill") if isinstance(p, ExpiryPill)]
        app.post_message(ExpiryPill.Toggled(pills[1].expiration))
        app.post_message(ExpiryPill.Toggled(pills[2].expiration))
        for _ in range(40):
            await pilot.pause(0.15)
            if second_exp in app.chain_snapshots and third_exp in app.chain_snapshots:
                break
        assert len(app.chain_expanded) == 3
        some_open_rows = calls_table.row_count
        assert some_open_rows > one_open_rows + 15
        assert puts_table.row_count == some_open_rows

        # Collapse the 2nd expiry -> 2 still open simultaneously
        app.post_message(ExpiryPill.Toggled(second_exp))
        await pilot.pause(0.05)
        assert len(app.chain_expanded) == 2
        assert second_exp not in app.chain_expanded
        assert third_exp in app.chain_expanded
        assert calls_table.row_count < some_open_rows
        assert puts_table.row_count == calls_table.row_count

        # Press '-' -> Collapse ALL expirations (exact 1 banner row per expiry)
        await pilot.press("-")
        await pilot.pause(0.05)
        assert len(app.chain_expanded) == 0
        assert calls_table.row_count == len(app.chain_expirations)
        assert puts_table.row_count == len(app.chain_expirations)

        # Press 'space' on a collapsed expiry banner row -> expands that single expiry
        await pilot.press("space")
        for _ in range(30):
            await pilot.pause(0.1)
            if len(app.chain_expanded) == 1 and calls_table.row_count > len(app.chain_expirations):
                break
        assert len(app.chain_expanded) == 1
        assert calls_table.row_count > len(app.chain_expirations) + 5

        # Press '+' -> Expand ALL expirations in parallel ("all open")
        await pilot.press("+")
        for _ in range(80):
            await pilot.pause(0.15)
            if not app.chain_loading_exps and len(app.chain_snapshots) == len(
                app.chain_expirations
            ):
                break
        assert len(app.chain_expanded) == len(app.chain_expirations)
        assert len(app.chain_snapshots) == len(app.chain_expirations)
        assert calls_table.row_count > some_open_rows
        assert puts_table.row_count == calls_table.row_count

        # Click '1 Solo' action pill (or 'n') -> back to ONE open expiry cleanly
        app.post_message(ExpiryActionPill.Triggered("solo"))
        await pilot.pause(0.05)
        assert len(app.chain_expanded) == 1

        # Test 's' / 'o' pane zoom inside Chain Mode (Calls-only / Puts-only / split)
        calls_pane = app.query_one("#chain-calls-pane", Vertical)
        puts_pane = app.query_one("#chain-puts-pane", Vertical)
        await pilot.press("s")
        assert puts_pane.has_class("hidden") and not calls_pane.has_class("hidden")
        await pilot.press("s")
        assert not puts_pane.has_class("hidden") and not calls_pane.has_class("hidden")
        await pilot.press("o")
        assert calls_pane.has_class("hidden") and not puts_pane.has_class("hidden")
        await pilot.press("o")
        assert not puts_pane.has_class("hidden") and not calls_pane.has_class("hidden")

        first_exp = app.chain_expiration
        # Press '.' in solo-open mode -> switches to next expiration
        await pilot.press(".")
        for _ in range(40):
            await pilot.pause(0.15)
            if app.chain_snapshot is not None and app.chain_snapshot.expiration != first_exp:
                break
        assert app.chain_snapshot is not None
        assert app.chain_snapshot.expiration != first_exp
        assert len(app.chain_expanded) == 1

        # Press 'm' -> widens strike window (±15 -> ±30)
        prev_window = app.chain_strike_window
        await pilot.press("m")
        await pilot.pause(0.05)
        assert app.chain_strike_window != prev_window

        # Press '2' -> switches live chain directly to NVDA (resets to 1 open expiry)
        await pilot.press("2")
        for _ in range(40):
            await pilot.pause(0.15)
            if app.chain_snapshot is not None and app.chain_snapshot.symbol == "NVDA":
                break
        assert app.chain_mode is True
        assert app.chain_snapshot is not None and app.chain_snapshot.symbol == "NVDA"
        assert len(app.chain_expanded) == 1
        assert calls_table.row_count > len(app.chain_expirations) + 10
        assert puts_table.row_count == calls_table.row_count

        # Press 'c' -> returns cleanly to dual tapes view
        await pilot.press("c")
        await pilot.pause(0.05)
        assert app.chain_mode is False
        assert not app.query_one("#tapes-container", Horizontal).has_class("hidden")
        assert app.query_one("#chain-pane", Vertical).has_class("hidden")
