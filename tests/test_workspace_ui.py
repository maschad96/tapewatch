"""Exercise workspace controls, restart, and precise alert replay in Textual."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_terminal_design import _app, _option, _share
from textual.widgets import Input, Select, Static

from tapewatch.alerts import Alert, AlertKind
from tapewatch.models import SentimentFilter
from tapewatch.preferences import Scan
from tapewatch.replay_view import ReplayScreen
from tapewatch.scanner import OptionFilters
from tapewatch.scanner_views import AlertsScreen
from tapewatch.settings_views import RulesModal, ScannersModal
from tapewatch.widgets import TapeDataTable


async def test_workspace_round_trip_and_recall(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(135, 35)) as pilot:
        await pilot.press("i")
        app.screen.query_one("#max-dte", Input).value = "0"
        app.screen.query_one("#min-premium", Input).value = "15000"
        app.screen.query_one("#signal", Select).value = SentimentFilter.BULLISH
        await pilot.press("enter", "j")
        assert isinstance(app.screen, ScannersModal)
        assert app.screen.query_one(Input).has_focus
        await pilot.press("enter")
        assert "name" in str(app.screen.query_one("#scanner-status", Static).content)
        app.screen.query_one(Input).value = "0DTE Momentum"
        await pilot.press("enter")
        assert app.preferences.active == "0DTE Momentum"
        await pilot.press("i", "ctrl+r")
        assert app.preferences.scan == Scan() and not bool(app.preferences.active)
        await pilot.press("j", "enter")
        assert app.preferences.scan == Scan(OptionFilters(15000, 0, 0), SentimentFilter.BULLISH)
        assert app.preferences.active == "0DTE Momentum"
        await pilot.press("2", "l", "y", "down", "enter", "o", "c")
        await pilot.pause()
        await pilot.press("m", "o", "escape", "p")
        assert app.paused
    restored = _app(tmp_path)
    async with restored.run_test(size=(135, 35)) as pilot:
        assert restored.active_ticker == "NVDA"
        assert restored.theme == "bloomberg-amber"
        assert restored.sidebar and restored.query_one("#watchlist-strip").has_class("sidebar")
        assert not restored.paused and not restored.desktop_enabled
        assert restored.zoom_mode == "options" and restored.query_one("#shares-pane").has_class(
            "hidden"
        )
        assert restored.query_one("#options-table", TapeDataTable).has_focus
        assert restored.preferences.active == "0DTE Momentum"
        assert restored.option_filters.max_dte == 0
        assert restored.sentiment_filter == SentimentFilter.BULLISH
        assert "0DTE Momentum" in str(restored.query_one("#feed-bar", Static).content)
        await pilot.press("c")
        await pilot.pause()
        assert restored.chain_strike_window == 30 and restored.chain_zoom == "puts"
        assert restored.query_one("#chain-calls-pane").has_class("hidden")
        await pilot.press("escape", "j")
        await pilot.click("#delete-scan")
        assert "again" in str(restored.screen.query_one("#scanner-status", Static).content)
        await pilot.pause(0.35)
        await pilot.click("#delete-scan")
        assert not restored.preferences.active and not restored.preferences.scanners
        assert restored.option_filters.min_premium == 15000


async def test_rule_editor_save_inherit_and_scanner_delete_guard(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(100, 29)) as pilot:
        await pilot.press("j")
        app.screen.query_one(Input).value = "SPY activity"
        await pilot.press("enter", "b", "e")
        screen = app.screen
        assert isinstance(screen, RulesModal)
        screen.query_one("#cooldown", Input).value = "-10"
        await pilot.press("ctrl+s")
        assert screen.is_mounted
        assert "Cooldown" in str(screen.query_one("#rule-status", Static).content)
        screen.query_one("#cooldown", Input).value = "60"
        await pilot.press("enter")
        assert app.preferences.default_rule.cooldown == 60
        await pilot.press("e")
        screen = app.screen
        screen.query_one("#rule-scope", Select).value = "SPY"
        await pilot.pause()
        assert screen.query_one("#cooldown", Input).value == "60"
        screen.query_one("#rule-scanner", Select).value = "0"
        await pilot.pause()
        assert screen.query_one("#share_notional", Input).disabled
        screen.query_one("#repeat_count", Input).value = "5"
        await pilot.click("#save-rule")
        assert app.preferences.rule_for("SPY").repeat_count == 5
        assert app.preferences.rule_for("SPY").scanner == "SPY activity"
        await pilot.press("escape", "j")
        await pilot.click("#delete-scan")
        assert "Unlink" in str(app.screen.query_one("#scanner-status", Static).content)
    restored = _app(tmp_path)
    async with restored.run_test(size=(100, 29)) as pilot:
        assert restored.alerts.preferences.rule_for("SPY").scanner == "SPY activity"
        await pilot.press("b", "e")
        restored.screen.query_one("#rule-scope", Select).value = "SPY"
        await pilot.pause()
        assert restored.screen.query_one("#repeat_count", Input).value == "5"
        await pilot.click("#reset-rule")
        assert not restored.preferences.overrides
        assert restored.preferences.rule_for("SPY").cooldown == 60


@pytest.mark.parametrize("share", [True, False])
async def test_alert_replay_is_exact_paused_and_observational(tmp_path: Path, share: bool) -> None:
    app = _app(tmp_path)
    stamp = datetime.now(UTC).replace(hour=17, minute=0, second=0, microsecond=0) - timedelta(
        days=1
    )
    async with app.run_test(size=(130, 32)) as pilot:
        shares = [
            _share(i).model_copy(update={"timestamp": stamp + timedelta(seconds=i)})
            for i in (-90, 0, 30)
        ]
        options = [
            _option(i, 10).model_copy(update={"timestamp": stamp, "id": f"x{i:03d}"})
            for i in range(170)
        ]
        options[0] = options[0].model_copy(update={"id": shares[1].id})
        trigger = shares[1] if share else options[0]
        app.storage.save_shares(shares)
        app.storage.save_options(options)
        app.alerts.history.appendleft(
            Alert(
                AlertKind.WHALE,
                stamp + timedelta(seconds=4),
                "SPY",
                "Test",
                trigger.activity,
                trigger=trigger,
            )
        )
        await pilot.press("2", "b", "z")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ReplayScreen)
        replay = screen.playback
        assert replay and replay.paused and replay.timestamp == stamp
        assert screen.grid.show_cursor and screen.grid.row_count == 150
        row = screen.grid.get_row_at(screen.grid.cursor_row)
        assert row[0].plain.startswith("◆") and (row[3].plain == "SHARES") == share
        await pilot.press("right")
        assert replay.timestamp == stamp + timedelta(seconds=30)
        await pilot.press("r")
        assert not replay.paused and 30 <= replay.position < 34
        await pilot.press("a")
        await pilot.pause()
        assert replay.timestamp == stamp and replay.paused
        await pilot.press("escape")
        assert isinstance(app.screen, AlertsScreen)
        assert app.active_ticker == "NVDA"
        assert app.storage.load_options(limit=500) and len(app.alerts.history) == 1
        assert not app._pending_alerts


@pytest.mark.parametrize(("keys", "control"), [(("j",), "#save-scan"), (("b", "e"), "#save-rule")])
async def test_settings_fit_standard_terminal(
    tmp_path: Path, keys: tuple[str, ...], control: str
) -> None:
    app = _app(tmp_path)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press(*keys)
        await pilot.pause()
        for w, h in ((80, 24), (123, 34), (80, 24)):
            await pilot.resize_terminal(w, h)
            await pilot.pause()
            button = app.screen.query_one(control)
            assert button.region.bottom <= h and button.region.right <= w
            assert app.screen.query_one("#modal-title").region.y >= 0
            assert app.screen.query_one(".settings-box").max_scroll_y == 0


async def test_missing_alert_uses_nearest_time_without_marking_an_unrelated_print(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    stamp = datetime.now(UTC).replace(hour=17, minute=0, second=0, microsecond=0)
    source = _option(0, 100).model_copy(update={"timestamp": stamp})
    alert = Alert(AlertKind.REPEAT, stamp, "SPY", "Test", source.activity, trigger=source)
    async with app.run_test(size=(108, 28)) as pilot:
        app.alerts.history.appendleft(alert)
        await pilot.press("b", "z")
        await pilot.pause()
        assert "No recording remains" in str(app.screen.query_one(".scan-summary", Static).content)
        await pilot.press("escape")
        times = [stamp - timedelta(seconds=10), stamp + timedelta(seconds=1)]
        app.storage.save_shares(
            [_share(i).model_copy(update={"timestamp": t}) for i, t in enumerate(times)]
        )
        await pilot.press("z")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ReplayScreen)
        assert screen.playback and screen.playback.paused and screen.playback.timestamp == times[1]
        assert "unavailable" in str(screen.note.content) and not screen.grid.show_cursor
