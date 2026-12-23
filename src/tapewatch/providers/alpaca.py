"""Optional Alpaca Markets v2 Equities + Options provider.

Activates when ALPACA_API_KEY and ALPACA_SECRET_KEY are set in the environment.
"""

from __future__ import annotations

import hashlib
import time
from datetime import date, datetime
from typing import Any

import httpx

from tapewatch.classifier import classify_share_print
from tapewatch.config import resolve_symbol
from tapewatch.models import (
    MarketSession,
    OptionChainSnapshot,
    OptionPrint,
    ProviderHealth,
    SharePrint,
    TickerSnapshot,
)
from tapewatch.providers.base import DataProvider
from tapewatch.providers.yahoo import YahooProvider


def _make_id(*parts: object) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


class AlpacaProvider(DataProvider):
    """Alpaca Data API v2 stocks latest trades/quotes with Yahoo options/index fallback."""

    name = "alpaca"

    def __init__(self, api_key: str, secret_key: str) -> None:
        self._client = httpx.AsyncClient(
            base_url="https://data.alpaca.markets",
            timeout=httpx.Timeout(12.0, connect=6.0),
            headers={
                "APCA-API-KEY-ID": api_key,
                "APCA-API-SECRET-KEY": secret_key,
                "Accept": "application/json",
            },
        )
        self._fallback = YahooProvider()
        self._seen: set[str] = set()

    async def close(self) -> None:
        await self._client.aclose()
        await self._fallback.close()

    def reset_for_new_day(self, trading_day: date) -> None:
        self._seen.clear()
        self._fallback.reset_for_new_day(trading_day)

    def seed_captured_option_volumes(self, captured: dict[str, int]) -> None:
        self._fallback.seed_captured_option_volumes(captured)

    async def health_check(self, symbols: list[str]) -> ProviderHealth:
        t0 = time.monotonic()
        try:
            r = await self._client.get("/v2/stocks/SPY/trades/latest")
            r.raise_for_status()
            dt = round((time.monotonic() - t0) * 1000.0, 1)
            return ProviderHealth(
                provider=self.name,
                ok=True,
                latency_ms=dt,
                message="Alpaca Data API v2 authenticated and reachable",
                streaming=True,
                tickers_checked=len(symbols),
            )
        except Exception as exc:
            dt = round((time.monotonic() - t0) * 1000.0, 1)
            return ProviderHealth(
                provider=self.name,
                ok=False,
                latency_ms=dt,
                message=f"Alpaca health check failed: {exc}",
                streaming=False,
                tickers_checked=0,
            )

    async def validate_symbol(self, symbol: str) -> tuple[bool, str]:
        return await self._fallback.validate_symbol(symbol)

    async def fetch_quotes(
        self,
        symbols: list[str],
        existing: dict[str, TickerSnapshot],
    ) -> tuple[dict[str, TickerSnapshot], list[SharePrint]]:
        snaps, fb_prints = await self._fallback.fetch_quotes(symbols, existing)
        specs = [resolve_symbol(s) for s in symbols]
        tape_syms = sorted({s.tape_symbol for s in specs})
        new_prints: list[SharePrint] = []
        try:
            r = await self._client.get(
                "/v2/stocks/snapshots", params={"symbols": ",".join(tape_syms)}
            )
            if r.status_code == 200:
                payload: dict[str, Any] = r.json()
                for sp in specs:
                    item = payload.get(sp.tape_symbol)
                    if not isinstance(item, dict):
                        continue
                    lt = item.get("latestTrade") or {}
                    lq = item.get("latestQuote") or {}
                    px = float(lt.get("p") or 0.0)
                    sz = int(lt.get("s") or 0)
                    ts_raw = lt.get("t")
                    if px <= 0 or sz <= 0 or not ts_raw:
                        continue
                    pid = _make_id("alp", sp.display, ts_raw, px, sz)
                    if pid in self._seen:
                        continue
                    self._seen.add(pid)
                    ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                    bid = float(lq["bp"]) if (lq.get("bp") or 0) > 0 else None
                    ask = float(lq["ap"]) if (lq.get("ap") or 0) > 0 else None
                    snap = snaps.get(sp.display)
                    new_prints.append(
                        classify_share_print(
                            print_id=pid,
                            symbol=sp.display,
                            source_symbol=sp.tape_symbol,
                            timestamp=ts,
                            price=px,
                            size=sz,
                            bid=bid or (snap.bid if snap else None),
                            ask=ask or (snap.ask if snap else None),
                            session=snap.session if snap else MarketSession.REGULAR,
                            is_live=True,
                            extra_tags=("IEX",),
                        )
                    )
        except Exception:
            pass
        return snaps, (new_prints or fb_prints)

    async def fetch_initial_shares(
        self,
        symbols: list[str],
        snapshots: dict[str, TickerSnapshot],
    ) -> list[SharePrint]:
        return await self._fallback.fetch_initial_shares(symbols, snapshots)

    async def fetch_options_tape(
        self,
        symbols: list[str],
        snapshots: dict[str, TickerSnapshot],
        initial: bool = False,
    ) -> list[OptionPrint]:
        self._fallback.options_interval = self.options_interval
        return await self._fallback.fetch_options_tape(symbols, snapshots, initial=initial)

    async def fetch_option_chain(
        self,
        symbol: str,
        expiration: date | None = None,
        snapshot: TickerSnapshot | None = None,
    ) -> OptionChainSnapshot | None:
        return await self._fallback.fetch_option_chain(
            symbol, expiration=expiration, snapshot=snapshot
        )
