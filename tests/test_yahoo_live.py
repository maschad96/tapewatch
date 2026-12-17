"""Live integration test against Yahoo Finance for all 8 default tickers."""

from __future__ import annotations

import pytest

from tapewatch.config import DEFAULT_TICKERS
from tapewatch.models import resolve_trading_day
from tapewatch.providers.yahoo import YahooProvider


@pytest.mark.asyncio
async def test_yahoo_live_all_default_tickers() -> None:
    provider = YahooProvider()
    try:
        symbols = list(DEFAULT_TICKERS)
        snaps, _ = await provider.fetch_quotes(symbols, {})
        # Every requested ticker including DJI (^DJI spot + DIA proxy) must resolve
        for sym in symbols:
            assert sym in snaps, f"Missing quote snapshot for {sym}"
            assert snaps[sym].price > 0, f"Zero price for {sym}"

        assert snaps["DJI"].is_proxy is True
        assert snaps["DJI"].spot_symbol == "^DJI"
        assert snaps["DJI"].tape_symbol == "DIA"

        shares = await provider.fetch_initial_shares(symbols, snaps)
        assert len(shares) >= 30, f"Expected live/session shares backfill, got {len(shares)}"
        assert {p.symbol for p in shares} >= {"DJI", "SPY", "QQQ", "NVDA"}

        options = await provider.fetch_options_tape(symbols, snaps, initial=True)
        assert len(options) >= 20, f"Expected live/session options tape, got {len(options)}"
        assert any(o.contract_type == "CALL" for o in options)
        assert any(o.contract_type == "PUT" for o in options)

        # Every watched ticker must carry a current-trading-day Put vs Call summary
        expected_day = resolve_trading_day()
        for sym in symbols:
            daily = snaps[sym].daily_options
            assert daily is not None, f"Missing daily_options for {sym}"
            assert daily.trading_day <= expected_day

        ok_amd, _ = await provider.validate_symbol("AMD")
        assert ok_amd is True
        ok_bad, _ = await provider.validate_symbol("ZZZZBAD99")
        assert ok_bad is False
    finally:
        await provider.close()
