"""Provider activity provenance without a live API or account."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from tapewatch.models import ET, ActivityKind, TickerSnapshot, resolve_trading_day
from tapewatch.providers.polygon import PolygonProvider
from tapewatch.providers.yahoo import YahooProvider
from tapewatch.widgets import render_daily_puts_calls


async def test_yahoo_cumulative_snapshot_delta_gap_and_correction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = YahooProvider()
    day = resolve_trading_day()
    stamp = int(datetime.combine(day, time(10), tzinfo=ET).timestamp())
    exp = int(datetime.combine(day + timedelta(days=2), time.min, tzinfo=UTC).timestamp())
    contract = "SPY261225C00100000"
    call = {
        "contractSymbol": contract,
        "volume": 2000,
        "openInterest": 1000,
        "strike": 100,
        "lastPrice": 3.0,
        "lastTradeDate": stamp,
        "bid": 2.80,
        "ask": 2.9,
    }
    result = {
        "optionChain": {
            "result": [
                {
                    "quote": {"regularMarketPrice": 100.0, "regularMarketTime": stamp},
                    "options": [{"expirationDate": exp, "calls": [call]}],
                }
            ]
        }
    }
    monkeypatch.setattr(provider, "_get_json", AsyncMock(return_value=result))
    snaps = {"SPY": TickerSnapshot(symbol="SPY", spot_symbol="SPY", tape_symbol="SPY")}
    try:
        (first,) = await provider.fetch_options_tape(["SPY"], snaps, initial=True)
        assert first.size == first.volume == 2000 and first.activity == ActivityKind.BACKFILL
        assert not first.is_whale and "SWEEP" not in first.tags and not first.is_live
        summary = snaps["SPY"].daily_options
        assert summary and summary.estimated
        assert "1 update" in render_daily_puts_calls(summary).plain
        assert not await provider.fetch_options_tape(["SPY"], snaps)
        call["volume"] = 4000
        (delta,) = await provider.fetch_options_tape(["SPY"], snaps)
        assert delta.activity == ActivityKind.ESTIMATE and delta.is_live
        assert delta.size == 2000 and delta.premium == 600000
        assert not delta.is_whale and "SWEEP" not in delta.tags
        assert "UNUSUAL" in delta.tags and delta.dte == 2
        call["volume"] = 3980
        assert not await provider.fetch_options_tape(["SPY"], snaps)
        call["volume"] = 4020
        (gap,) = await provider.fetch_options_tape(["SPY"], snaps, initial=True)
        assert gap.size == 20 and gap.activity == ActivityKind.BACKFILL
        assert gap.timestamp.timestamp() == stamp
        provider.reset_for_new_day(day)
        provider.seed_captured_option_volumes({contract: 4005})
        (restart,) = await provider.fetch_options_tape(["SPY"], snaps, initial=True)
        assert restart.size == 15 and not restart.is_observation
        provider.reset_for_new_day(day)
        call["lastTradeDate"] = stamp - 86400
        (prior,) = await provider.fetch_options_tape(["SPY"], snaps, initial=True)
        assert prior.activity == ActivityKind.BACKFILL
        call.update({"lastTradeDate": stamp, "volume": 12})
        (new,) = await provider.fetch_options_tape(["SPY"], snaps)
        assert new.size == 12 and new.activity == ActivityKind.BACKFILL
        call["volume"] = 17
        (change,) = await provider.fetch_options_tape(["SPY"], snaps)
        assert change.size == 5 and change.activity == ActivityKind.ESTIMATE
    finally:
        await provider.close()


async def test_polygon_only_full_last_trade_counts_as_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = PolygonProvider("fixture")
    day = resolve_trading_day()
    stamp = int(datetime.combine(day, time(11), tzinfo=ET).timestamp() * 1e9)
    row: dict[str, dict[str, str | int | float]] = {
        "details": {
            "ticker": "O:SPY261225C00100000",
            "contract_type": "call",
            "strike_price": 100,
            "expiration_date": (day + timedelta(days=2)).isoformat(),
        },
        "day": {"volume": 3000, "close": 2.0, "last_updated": stamp},
        "last_trade": {"price": 2.0, "sip_timestamp": stamp},
    }
    snaps = {"SPY": TickerSnapshot(symbol="SPY", spot_symbol="SPY", tape_symbol="SPY")}

    async def request(*args: object, **kwargs: object) -> httpx.Response:
        return httpx.Response(200, json={"results": [row]})

    monkeypatch.setattr(provider._client, "get", request)
    fallback = AsyncMock(return_value=[])
    monkeypatch.setattr(provider._fallback, "fetch_options_tape", fallback)
    try:
        (first,) = await provider.fetch_options_tape(["SPY"], snaps, initial=True)
        assert not first.is_whale and first.activity == ActivityKind.BACKFILL
        assert not await provider.fetch_options_tape(["SPY"], snaps)
        row["day"]["volume"] = 4600
        (est,) = await provider.fetch_options_tape(["SPY"], snaps)
        assert est.size == 1600 and est.activity == ActivityKind.ESTIMATE and not est.is_whale
        row["day"]["volume"] = 7000
        row["last_trade"] = {"price": 2, "size": 2000, "sip_timestamp": stamp + 1_000_000_000}
        (op,) = await provider.fetch_options_tape(["SPY"], snaps)
        assert op.size == 2000 and op.volume == 7000 and op.activity == ActivityKind.EXECUTION
        assert op.is_whale and not await provider.fetch_options_tape(["SPY"], snaps)
        assert snaps["SPY"].daily_options and snaps["SPY"].daily_options.call_contracts == 7000
        fallback.assert_not_awaited()
    finally:
        await provider.close()
