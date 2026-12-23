"""Offline visual and interaction checks against Textual's real table renderer."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from rich.style import Style
from textual.widgets import Static

from tapewatch.app import TapeWatchApp
from tapewatch.chain_view import heat_limits, leg_cells, leg_columns
from tapewatch.classifier import (
    build_option_chain_snapshot,
    classify_option_print,
    classify_share_print,
)
from tapewatch.config import Settings
from tapewatch.models import (
    OptionChainLeg,
    OptionChainSnapshot,
    OptionPrint,
    SharePrint,
    TickerSnapshot,
    resolve_trading_day,
)
from tapewatch.providers.yahoo import YahooProvider
from tapewatch.themes import MIDNIGHT, PALETTES
from tapewatch.widgets import (
    ChainDataTable,
    ShortcutBar,
    TapeDataTable,
    TickerChip,
    premium_bar,
    sparkline,
)


class FixtureProvider(YahooProvider):
    """Synthetic chain with uneven concentrations, fractional strikes and one missing leg."""

    async def fetch_option_chain(
        self, symbol: str, expiration: date | None = None, snapshot: TickerSnapshot | None = None
    ) -> OptionChainSnapshot:
        today = resolve_trading_day()
        dates = [today + timedelta(days=i) for i in (2, 9, 16)]
        exp = expiration or dates[0]
        calls = [
            OptionChainLeg(
                contract_symbol=f"{symbol}{exp}{i}C",
                contract_type="CALL",
                expiration=exp,
                strike=100 + i * 0.25,
                volume=2500 if i == 0 else 25,
                open_interest=10000 if i == 1 else 100,
                last=2.50,
                bid=2.45,
                ask=2.50,
                implied_volatility=0.3,
            )
            for i in range(-40, 41)
        ]
        puts = [
            leg.model_copy(
                update={
                    "contract_type": "PUT",
                    "contract_symbol": leg.contract_symbol[:-1] + "P",
                    "volume": 80,
                    "open_interest": 200,
                    "last": 2.45,
                }
            )
            for leg in calls
            if leg.strike != 100.5
        ]
        return build_option_chain_snapshot(
            symbol=symbol,
            source_symbol=symbol,
            spot_price=100.0,
            spot_change_pct=1.23,
            expiration=exp,
            expirations=dates,
            calls=calls,
            puts=puts,
            today=today,
        )


def _app(path: Path) -> TapeWatchApp:
    return TapeWatchApp(
        settings=Settings(
            TAPEWATCH_WATCHLIST_PATH=path / "watch.json", TAPEWATCH_DB_PATH=path / "tape.db"
        ),
        tickers_override=["SPY", "NVDA"],
        provider=FixtureProvider(),
        enable_background_tasks=False,
    )


def _share(i: int) -> SharePrint:
    return classify_share_print(
        print_id=f"s{i}",
        symbol="SPY",
        source_symbol="SPY",
        timestamp=datetime.now(UTC) + timedelta(seconds=i),
        price=100 + i,
        size=10,
        bid=99.99,
        ask=100.0,
    )


def _option(i: int, size: int) -> OptionPrint:
    ts = datetime.now(UTC) + timedelta(seconds=i)
    return classify_option_print(
        print_id=f"o{i}",
        symbol="SPY",
        source_symbol="SPY",
        contract_symbol="TEST100C",
        strike=100,
        contract_type="CALL",
        timestamp=ts,
        expiration=ts.date() + timedelta(days=7),
        price=2,
        size=size,
        volume=size,
        open_interest=200,
        bid=1.99,
        ask=2,
    )


def test_sparkline_and_premium_edges() -> None:
    assert sparkline([]) == ""
    assert sparkline([5, 5, 5]) == "▄▄▄"
    assert sparkline([1000, 1, 8, 1], width=3) == "▁█▁"
    assert premium_bar(0, 0) == ""
    assert premium_bar(1, 100000) == "▏"
    assert premium_bar(1, 16) == "▌"
    assert premium_bar(12, 24) == "████"
    assert premium_bar(24, 24) == "████████"


@pytest.mark.asyncio
async def test_chip_keeps_proxy_prices_out_of_the_index(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app.tickers = ["DJI"]
    async with app.run_test(size=(120, 30)):
        chip = list(app.query(TickerChip))[1]
        snap = TickerSnapshot(
            symbol="DJI", spot_symbol="^DJI", tape_symbol="DIA", is_proxy=True, price=42000
        )
        chip.refresh_snapshot(snap, [_share(1), _share(0)])
        snap.price = 41990
        chip.refresh_snapshot(snap)
        chip.refresh_snapshot(snap)
        assert "DJI*" in str(chip.border_title)
        assert "█▁" in str(chip.render())


@pytest.mark.asyncio
async def test_tape_scales_selection_and_new_rows(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(168, 38)) as pilot:
        app.snapshots["SPY"] = TickerSnapshot(
            symbol="SPY", spot_symbol="SPY", tape_symbol="SPY", price=101
        )
        app._ingest_shares([_share(0), _share(1)], persist=False)
        app._ingest_options([_option(0, 50), _option(1, 100)], persist=False)
        app._render_all(reset_scroll=True)
        await pilot.pause()
        shares = app.query_one("#shares-table", TapeDataTable)
        options = app.query_one("#options-table", TapeDataTable)
        assert shares.region.y == options.region.y and shares.size.width < options.size.width
        assert shares.inspected is None and options.inspected is None
        assert options.get_cell("o0", "Flow").plain.strip() == "████"
        assert options.get_cell("o1", "Prem").justify == "right"
        assert "▁█" in str(list(app.query(TickerChip))[1].render())
        await pilot.press("enter")
        assert shares.inspected == "s1"
        await pilot.click("#options-table", offset=(2, 1))
        assert options.inspected == "o1" and shares.inspected is None

        app._ingest_options([_option(2, 200)], persist=True)
        backfill = _share(2).model_copy(update={"is_live": False})
        app._ingest_shares([backfill, _share(3)], persist=True)
        app._render_all()
        await pilot.pause(0.05)
        assert set(shares.arrivals) == {"s3"}
        assert options.get_cell("o0", "Flow").plain.strip() == "██"
        assert options.cursor_row == 1 and options.inspected == "o1"
        fresh = next(iter(options.render_line(1))).style
        assert fresh and fresh.bgcolor == Style(bgcolor=MIDNIGHT.flash).bgcolor
        selected = next(s for s in options.render_line(2) if "BULL" in s.text)
        assert selected.style is not None
        assert selected.style.bgcolor == Style(bgcolor=MIDNIGHT.selection).bgcolor
        assert selected.style.color == Style(color=MIDNIGHT.up).color

        options.arrivals["o2"] = 0
        app._flush_dirty_ui()
        assert not options.arrivals
        faded = next(iter(options.render_line(1))).style
        assert faded and faded.bgcolor not in (fresh.bgcolor, selected.style.bgcolor)
        await pilot.press("w")
        assert options.inspected is None
        await pilot.press("w", "p")
        assert "Resume" in app.query_one(ShortcutBar).render().plain


@pytest.mark.asyncio
async def test_mirrored_chain_heat_and_navigation(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(168, 34)) as pilot:
        await pilot.press("c")
        await pilot.pause()
        assert "Fold" in app.query_one(ShortcutBar).render().plain
        calls, strikes, puts = app.query(ChainDataTable)
        assert list(calls.columns) == list(reversed(puts.columns))
        assert list(strikes.columns) == ["Strike"]
        assert "Strike" not in calls.columns
        assert calls.row_count == strikes.row_count == puts.row_count == 34
        assert app.chain_snapshot is not None
        assert heat_limits(app.chain_snapshot) == (2500, 10000)
        center = strikes.cursor_row
        atm, above = app._chain_row_order[center : center + 2]
        assert "100.25" in strikes.get_cell(above, "Strike").plain
        assert calls.get_cell(atm, "Vol").style != calls.get_cell(above, "Vol").style
        assert calls.get_cell(atm, "OI").style != calls.get_cell(above, "OI").style
        assert puts.get_cell(app._chain_row_order[center + 2], "Vol").plain.strip() == "–"
        assert "on" not in str(
            leg_cells(leg_columns(35), None, ask_bid=(0, 0), limits=(0, 0), wall=False)[0].style
        )
        await pilot.press("down")
        assert all(t.cursor_row == center + 1 for t in (calls, strikes, puts))
        assert "100.25" in str(app.query_one("#inspector", Static).render())
        puts.scroll_to(y=11, animate=False, immediate=True, force=True)
        await pilot.pause()
        assert all(t.scroll_y == 11 for t in (calls, strikes, puts))
        await pilot.press("o", "down", "o", "m")
        assert calls.cursor_row == strikes.cursor_row == puts.cursor_row
        assert calls.row_count == strikes.row_count == puts.row_count == 64
        await pilot.press("-")
        assert strikes.row_count == 3
        await pilot.click("#chain-strike-table", offset=(3, 1))
        await pilot.pause()
        assert strikes.row_count == 64
        await pilot.press("+")
        await pilot.pause()
        assert len(app.chain_expanded) == 3
        assert calls.row_count == strikes.row_count == puts.row_count == 186
        await pilot.press("n", "l")
        await pilot.resize_terminal(120, 32)
        await pilot.pause()
        assert not calls.max_scroll_x and not puts.max_scroll_x
        assert "Vol" in calls.columns and "OI" in puts.columns
        assert calls.row_count == strikes.row_count == puts.row_count == 64
        await pilot.press("escape")
        assert "Chain" in app.query_one(ShortcutBar).render().plain


@pytest.mark.asyncio
async def test_themes_sidebar_and_held_history(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(168, 36)) as pilot:
        app._ingest_shares([_share(i) for i in range(50)], persist=False)
        app._render_all(reset_scroll=True)
        await pilot.pause()
        shares = app.query_one("#shares-table", TapeDataTable)
        height = shares.size.height
        await pilot.press("l")
        await pilot.pause()
        assert shares.size.height > height
        assert "Strip" in app.query_one(ShortcutBar).render().plain
        shares.scroll_to(y=8, animate=False, immediate=True, force=True)
        app._render_all()
        for key in list(PALETTES)[1:]:
            await pilot.press("y", "down", "enter")
            await pilot.pause()
            assert app.theme == key
            assert PALETTES[key].up in str(shares.get_cell("s1", "Signal").style)
            assert shares.scroll_y == 8
        await pilot.press("y", "up", "escape")
        assert app.theme == "high-contrast"
        await pilot.press("l")
        assert shares.size.height == height


@pytest.mark.asyncio
async def test_premium_scale_tracks_loaded_history_and_scope(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(140, 32)) as pilot:
        app._ingest_options([_option(1, 100), _option(0, 200)], persist=False)
        app._options_display_limit = 1
        app._render_options_table()
        options = app.query_one("#options-table", TapeDataTable)
        assert options.get_cell("o1", "Flow").plain.strip() == "████████"
        assert app._append_older_options() == 1
        assert options.get_cell("o1", "Flow").plain.strip() == "████"
        assert options.get_cell("o0", "Flow").plain.strip() == "████████"
        big = _option(2, 800).model_copy(update={"symbol": "NVDA", "source_symbol": "NVDA"})
        app._ingest_options([big], persist=False)
        app._render_all(reset_scroll=True)
        assert options.get_cell("o1", "Flow").plain.strip() == "█"
        await pilot.press("1")
        assert options.get_cell("o1", "Flow").plain.strip() == "████"
        assert not options.arrivals


@pytest.mark.asyncio
async def test_compact_strip_reveals_active_chip_and_footer_is_clickable(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app.tickers = ["SPY", "NVDA", "AMD", "AMZN", "MSFT", "TSLA", "QQQ", "META"]
    async with app.run_test(size=(168, 34)) as pilot:
        strip = app.query_one("#watchlist-strip")
        assert not strip.max_scroll_x
        await pilot.resize_terminal(116, 28)
        await pilot.press("8")
        await pilot.pause()
        chip = app.query_one("TickerChip.active", TickerChip)
        assert chip.symbol == "META"
        assert strip.region.contains_region(chip.region)
        await pilot.press("l")
        await pilot.pause()
        assert strip.region.contains_region(chip.region)
        assert await pilot.click("#shortcuts", offset=(1, 0))
        assert app.chain_mode
        assert await pilot.click("#shortcuts", offset=(1, 0))
        assert not app.chain_mode
