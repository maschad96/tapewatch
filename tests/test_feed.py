"""Polling health and contract continuity, independent of live market traffic."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from test_terminal_design import _app

from tapewatch.alerts import AlertBook
from tapewatch.feed import Continuity, FeedMonitor, OptionBatch, PollReport, State, age_label
from tapewatch.feed_view import FeedScreen
from tapewatch.models import ET, ActivityKind, resolve_trading_day
from tapewatch.providers.yahoo import YahooProvider
from tapewatch.scanner import hot_contracts
from tapewatch.scanner_views import HotScreen

NOW = datetime.now(UTC)


def test_quiet_poll_misses_stale_and_recovered() -> None:
    feed = FeedMonitor(3, 8)
    tickers = ["SPY", "AMD"]
    assert feed.summary(tickers, NOW).options == State.WAIT
    feed.record_quotes(tickers, {"SPY"}, NOW, "test")
    feed.record_options(tickers, [], NOW, "test")
    status = feed.summary(tickers, NOW)
    assert status.options == State.OK and status.quotes == State.MISSED
    assert status.misses == 1 and status.coverage == "—"
    feed.record_options(["SPY"], None, NOW + timedelta(seconds=10), "test")
    status = feed.summary(tickers, NOW + timedelta(seconds=20))
    assert status.quotes == State.STALE and status.options == State.MISSED
    assert age_label(status.option_age) == "20s" and status.misses == 2
    assert feed.summary(tickers, NOW + timedelta(seconds=25)).options == State.STALE
    feed.record_options(tickers, [], NOW + timedelta(seconds=30), "test")
    status = feed.summary(tickers, NOW + timedelta(seconds=32))
    assert status.option_age == 2 and status.options == State.OK and status.misses == 2
    continuity = Continuity()
    continuity.finish("SPY", NOW, {"SPY-C"})
    assert not continuity.start("SPY", NOW + timedelta(seconds=25), 8)


@pytest.mark.parametrize("bad", ["exception", "empty", "different"])
async def test_missing_expiry_is_not_an_observation_on_recovery(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    provider = YahooProvider()
    day = resolve_trading_day()
    stamp = int(datetime.combine(day, time(11), ET).timestamp())
    first = int(datetime.combine(day, time.min, UTC).timestamp())
    second = first + 86400
    volumes = {first: 10, second: 10}
    broken = False
    outage = False

    async def request(url: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        expiry = int(params["date"]) if params else first
        if outage or (broken and params and bad == "exception"):
            raise TimeoutError
        if broken and params and bad == "different":
            expiry = first
        call = {
            "contractSymbol": f"SPY{expiry}C",
            "strike": 100,
            "lastPrice": 2.0,
            "volume": volumes[expiry],
            "lastTradeDate": stamp,
        }
        result = {
            "quote": {"regularMarketPrice": 100.0, "regularMarketTime": stamp},
            "expirationDates": [first, second],
            "options": [
                {
                    "expirationDate": expiry,
                    "calls": [] if broken and params and bad == "empty" else [call],
                }
            ],
        }
        return {"optionChain": {"result": [result]}}

    monkeypatch.setattr(provider, "_get_json", request)
    try:
        quiet = await provider.fetch_options_tape(["SPY"], {}, initial=True)
        assert len(quiet) == 2 and not quiet.reports["SPY"].partial
        again = await provider.fetch_options_tape(["SPY"], {})
        assert not again and again.reports["SPY"].ok
        broken = True
        volumes[first] += 5
        gap = await provider.fetch_options_tape(["SPY"], {})
        assert gap.reports["SPY"].missing == (day + timedelta(days=1),)
        assert gap.reports["SPY"].partial and len(gap) == 1
        assert gap[0].size == 5 and gap[0].is_observation
        broken = False
        volumes[first] += 10
        volumes[second] += 10000
        recovered = await provider.fetch_options_tape(["SPY"], {})
        assert len(recovered) == 2 and not recovered.reports["SPY"].partial
        delayed = next(x for x in recovered if x.expiration != day)
        assert delayed.size == 10000 and delayed.activity == ActivityKind.BACKFILL
        assert delayed.timestamp.timestamp() == stamp
        ranked = hot_contracts(recovered, datetime.now(UTC))
        assert len(ranked) == 1 and ranked[0].latest.expiration == day
        assert not AlertBook().observe(recovered, datetime.now(UTC))
        volumes[second] += 2
        (live,) = await provider.fetch_options_tape(["SPY"], {})
        assert live.is_observation and live.size == 2
        outage = True
        failed = await provider.fetch_options_tape(["SPY"], {})
        assert not failed and not failed.reports["SPY"].ok
        outage = False
        volumes[first] += 20
        (after_outage,) = await provider.fetch_options_tape(["SPY"], {})
        assert not after_outage.is_observation and after_outage.size == 20
        volumes[first] -= 4
        assert not await provider.fetch_options_tape(["SPY"], {})
        volumes[first] += 6
        (corrected,) = await provider.fetch_options_tape(["SPY"], {})
        assert corrected.size == 2 and not corrected.is_observation
        volumes[first] += 7
        (normal,) = await provider.fetch_options_tape(["SPY"], {})
        assert normal.size == 7 and normal.is_observation
    finally:
        await provider.close()


async def test_polling_channels_are_independent_and_hot_status_tracks_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path)
    today = resolve_trading_day()
    targets = (today, today + timedelta(days=1))
    reports = {
        "SPY": PollReport("yahoo", True, targets, targets[:1]),
        "NVDA": PollReport("yahoo", True, targets, targets),
    }
    monkeypatch.setattr(app.provider, "fetch_quotes", AsyncMock(side_effect=TimeoutError()))
    monkeypatch.setattr(
        app.provider, "fetch_options_tape", AsyncMock(return_value=OptionBatch([], reports))
    )
    async with app.run_test(size=(130, 34)) as pilot:
        await app._refresh_cycle()
        summary = app.feed.summary(app.tickers, datetime.now(UTC))
        assert summary.options == State.PARTIAL and summary.quotes == State.MISSED
        assert summary.coverage == "3/4" and summary.misses == 3
        await pilot.press("u")
        assert isinstance(app.screen, FeedScreen)
        assert app.screen.grid.row_count == 2
        assert app.screen.grid.get_row_at(0)[-1].plain == f"{targets[1]:%m/%d}"
        app.screen._update_health()
        await pilot.press("escape", "h")
        assert isinstance(app.screen, HotScreen)
        await pilot.pause()
        assert "PARTIAL" in str(app.screen.banner.content)
        assert "LIVE" not in str(app.screen.banner.content)
        await pilot.press("t")
        assert "CAPTURE" in str(app.screen.banner.content)
        await pilot.press("escape", "2", "h")
        await pilot.pause()
        assert isinstance(app.screen, HotScreen)
        assert "LIVE" in str(app.screen.banner.content)


async def test_cli_health_rejects_incomplete_chains_and_respects_quiet_polls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = YahooProvider()
    day = resolve_trading_day()
    dates = (day, day + timedelta(days=2))
    report = {"SPY": PollReport("yahoo", True, dates, dates[:1])}
    monkeypatch.setattr(provider, "fetch_quotes", AsyncMock(return_value=({"SPY": object()}, [])))
    monkeypatch.setattr(
        provider, "fetch_options_tape", AsyncMock(return_value=OptionBatch([], report))
    )
    try:
        result = await provider.health_check(["SPY"])
        assert not result.ok and "coverage 1/2" in result.message
        report["SPY"] = PollReport("yahoo", True, dates, dates)
        assert (await provider.health_check(["SPY"])).ok
    finally:
        await provider.close()


async def test_empty_daily_proxy_history_uses_only_latest_historical_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tapewatch.models import MarketSession, TickerSnapshot

    provider = YahooProvider()
    day = resolve_trading_day()
    today = int(datetime.combine(day, time(9, 30), ET).timestamp())
    prior = day - timedelta(days=1)
    while prior.weekday() >= 5:
        prior -= timedelta(days=1)
    stamp = int(datetime.combine(prior, time(10), ET).timestamp())
    snap = TickerSnapshot(symbol="DJI", spot_symbol="^DJI", tape_symbol="DIA", vwap=110.0)
    calls: list[str] = []

    async def request(url: str, params: dict[str, str]) -> dict[str, Any]:
        assert url.endswith("/DIA")
        calls.append(params["range"])
        if params["range"] == "1d":
            return {"chart": {"result": [{"timestamp": []}]}}
        quotes = {
            "open": [98, 99],
            "close": [99, 100],
            "high": [99, 100],
            "low": [98, 99],
            "volume": [300, 450],
        }
        return {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "currentTradingPeriod": {
                                "regular": {"start": today, "end": today + 23400}
                            }
                        },
                        "timestamp": [stamp - 86400, stamp],
                        "indicators": {"quote": [quotes]},
                    }
                ]
            }
        }

    monkeypatch.setattr(provider, "_get_json", request)
    try:
        (bar,) = await provider.fetch_initial_shares(["DJI"], {"DJI": snap})
        assert calls == ["1d", "5d"] and bar.size == 450
        assert bar.timestamp.timestamp() == stamp and bar.session == MarketSession.REGULAR
        assert bar.source_symbol == "DIA" and bar.activity == ActivityKind.BACKFILL
        assert f"{prior:%m/%d}" in bar.tags and snap.vwap == 110.0
    finally:
        await provider.close()


async def test_feed_bar_mouse_actions_and_background_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tapewatch.settings_views import ScannersModal

    app = _app(tmp_path)
    day = resolve_trading_day()
    data = {s: PollReport("yahoo", True, (day,), (day,)) for s in app.tickers}
    monkeypatch.setattr(app.provider, "fetch_quotes", AsyncMock(return_value=({}, [])))
    monkeypatch.setattr(
        app.provider, "fetch_options_tape", AsyncMock(return_value=OptionBatch([], data))
    )
    async with app.run_test(size=(120, 29)) as pilot:
        await pilot.click("#feed-bar", offset=(4, 0))
        status = app.screen
        assert isinstance(status, FeedScreen)
        await app._refresh_cycle()
        status._update_health()
        assert status.grid.get_row_at(0)[6].plain == "1/1"
        await pilot.press("escape")
        await pilot.click("#feed-bar", offset=(114, 0))
        assert isinstance(app.screen, ScannersModal)
        await pilot.press("escape", "h")
        await pilot.pause()
        hot = app.screen
        assert isinstance(hot, HotScreen)
        assert "LIVE" in str(hot.banner.content)
        data["SPY"] = PollReport("yahoo", False, (day,))
        await app._refresh_cycle()
        hot._rank()
        assert "MISSED" in str(hot.banner.content)
        data["SPY"] = PollReport("yahoo", True, (day,), (day,))
        await app._refresh_cycle()
        hot._rank()
        assert "LIVE" in str(hot.banner.content) and hot.grid.row_count == 0


async def test_polygon_page_limit_and_fallback_breaks_cumulative_continuity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from tapewatch.providers.polygon import PolygonProvider

    day = resolve_trading_day()
    provider = PolygonProvider("fixture")
    stamp = int(datetime.combine(day, time(10), ET).timestamp() * 1e9)
    row: dict[str, dict[str, str | int | float]] = {
        "details": {
            "ticker": "O:SPY100C",
            "strike_price": 100,
            "contract_type": "call",
            "expiration_date": day.isoformat(),
        },
        "day": {"last_updated": stamp, "close": 2.0, "volume": 50},
    }
    partial = httpx.Response(200, json={"results": [row], "next_url": "more"})
    row["day"]["volume"] = 2000
    back = httpx.Response(200, json={"results": [row]})
    row["day"]["volume"] = 2010
    next_batch = httpx.Response(200, json={"results": [row]})
    monkeypatch.setattr(
        provider._client,
        "get",
        AsyncMock(
            side_effect=[
                partial,
                httpx.Response(503),
                back,
                next_batch,
            ]
        ),
    )
    fallback = PollReport("yahoo", True, (day,), (day,))
    monkeypatch.setattr(
        provider._fallback,
        "fetch_options_tape",
        AsyncMock(return_value=OptionBatch([], {"SPY": fallback})),
    )
    try:
        snapshot = await provider.fetch_options_tape(["SPY"], {}, initial=True)
        assert snapshot.reports["SPY"].partial and snapshot.reports["SPY"].limited
        yahoo = await provider.fetch_options_tape(["SPY"], {})
        assert yahoo.reports["SPY"] == fallback
        (gap,) = await provider.fetch_options_tape(["SPY"], {})
        assert gap.size == 1950 and not gap.is_observation
        (live,) = await provider.fetch_options_tape(["SPY"], {})
        assert live.size == 10 and live.is_observation
    finally:
        await provider.close()
