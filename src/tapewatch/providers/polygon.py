"""Optional Massive / Polygon.io SIP Equities + OPRA Options provider.

Activates automatically when MASSIVE_API_KEY or POLYGON_API_KEY is set in the environment.
Uses header-based Bearer authentication (never puts secrets in URLs or logs).
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import UTC, date, datetime
from typing import Any, Literal

import httpx

from tapewatch.classifier import classify_option_print, classify_share_print
from tapewatch.config import resolve_symbol
from tapewatch.feed import Continuity, OptionBatch, PollReport
from tapewatch.models import (
    ET,
    ActivityKind,
    DailyOptionsLedger,
    MarketSession,
    OptionChainSnapshot,
    OptionPrint,
    ProviderHealth,
    SharePrint,
    TickerSnapshot,
    resolve_trading_day,
)
from tapewatch.providers.base import DataProvider
from tapewatch.providers.yahoo import YahooProvider


def _make_id(*parts: object) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


class PolygonProvider(DataProvider):
    """Massive / Polygon.io REST tick-level trades & options snapshot provider."""

    name = "polygon"

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key
        self._base = "https://api.polygon.io"
        self._client = httpx.AsyncClient(
            base_url=self._base,
            timeout=httpx.Timeout(12.0, connect=6.0),
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        )
        self._sem = asyncio.Semaphore(5)
        self._fallback = YahooProvider()
        self._seen_trade_ids: set[str] = set()
        self._option_volumes: dict[str, int] = {}
        self._continuity = Continuity()
        self._day_ledger = DailyOptionsLedger()

    async def close(self) -> None:
        await self._client.aclose()
        await self._fallback.close()

    def reset_for_new_day(self, trading_day: date) -> None:
        self._seen_trade_ids.clear()
        self._option_volumes.clear()
        self._continuity = Continuity()
        self._day_ledger = DailyOptionsLedger()
        self._fallback.reset_for_new_day(trading_day)

    def seed_captured_option_volumes(self, captured: dict[str, int]) -> None:
        self._fallback.seed_captured_option_volumes(captured)
        for contract, volume in captured.items():
            self._option_volumes[contract] = max(volume, self._option_volumes.get(contract, 0))

    async def health_check(self, symbols: list[str]) -> ProviderHealth:
        t0 = time.monotonic()
        try:
            r = await self._client.get("/v2/aggs/ticker/SPY/prev")
            r.raise_for_status()
            dt = round((time.monotonic() - t0) * 1000.0, 1)
            return ProviderHealth(
                provider=self.name,
                ok=True,
                latency_ms=dt,
                message="Massive/Polygon API authenticated and reachable",
                streaming=True,
                tickers_checked=len(symbols),
            )
        except Exception as exc:
            dt = round((time.monotonic() - t0) * 1000.0, 1)
            return ProviderHealth(
                provider=self.name,
                ok=False,
                latency_ms=dt,
                message=f"Polygon health check failed: {exc}",
                streaming=False,
                tickers_checked=0,
            )

    async def validate_symbol(self, symbol: str) -> tuple[bool, str]:
        spec = resolve_symbol(symbol)
        try:
            r = await self._client.get(f"/v3/reference/tickers/{spec.tape_symbol}")
            if r.status_code == 200:
                name = (r.json().get("results") or {}).get("name") or spec.display
                return True, f"{spec.display} ({name})"
        except Exception:
            pass
        return await self._fallback.validate_symbol(symbol)

    async def fetch_quotes(
        self,
        symbols: list[str],
        existing: dict[str, TickerSnapshot],
    ) -> tuple[dict[str, TickerSnapshot], list[SharePrint]]:
        # Use Polygon snapshot for stocks + recent trades when entitled; fall back cleanly on
        # plan-tier 403s (e.g. Stocks-only or Options-only keys).
        snaps, fallback_prints = await self._fallback.fetch_quotes(symbols, existing)
        new_prints: list[SharePrint] = []

        async def _trades_for(sym: str) -> list[SharePrint]:
            spec = resolve_symbol(sym)
            async with self._sem:
                try:
                    r = await self._client.get(
                        f"/v3/trades/{spec.tape_symbol}", params={"limit": 12, "order": "desc"}
                    )
                    if r.status_code != 200:
                        return []
                    rows: list[dict[str, Any]] = r.json().get("results") or []
                except Exception:
                    return []
            snap = snaps.get(spec.display)
            out: list[SharePrint] = []
            for row in rows:
                px = float(row.get("price") or 0.0)
                sz = int(row.get("size") or 0)
                ns = int(row.get("sip_timestamp") or 0)
                if px <= 0 or sz <= 0 or ns <= 0:
                    continue
                pid = _make_id("pg", spec.display, ns, px, sz)
                if pid in self._seen_trade_ids:
                    continue
                self._seen_trade_ids.add(pid)
                out.append(
                    classify_share_print(
                        print_id=pid,
                        symbol=spec.display,
                        source_symbol=spec.tape_symbol,
                        timestamp=datetime.fromtimestamp(ns / 1e9, tz=UTC),
                        price=px,
                        size=sz,
                        bid=snap.bid if snap else None,
                        ask=snap.ask if snap else None,
                        session=snap.session if snap else MarketSession.REGULAR,
                        is_live=True,
                        extra_tags=("SIP",),
                    )
                )
            return out

        batches = await asyncio.gather(*(_trades_for(s) for s in symbols))
        for b in batches:
            new_prints.extend(b)
        return snaps, (new_prints or fallback_prints)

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
    ) -> OptionBatch:
        reports: dict[str, PollReport] = {}

        async def _opts_for(sym: str) -> list[OptionPrint] | None:
            spec = resolve_symbol(sym)
            observed: set[str] = set()
            async with self._sem:
                try:
                    r = await self._client.get(
                        f"/v3/snapshot/options/{spec.tape_symbol}",
                        params={"limit": 100},
                    )
                    if r.status_code != 200:
                        return None
                    payload = r.json()
                    rows: list[dict[str, Any]] = payload.get("results") or []
                except Exception:
                    return None
            if not rows:
                return None
            out: list[OptionPrint] = []
            now = datetime.now(UTC)
            previous_contracts = self._continuity.start(sym, now, self.options_interval)
            trading_day = resolve_trading_day(now)
            for row in rows:
                det = row.get("details") or {}
                day = row.get("day") or {}
                lt = row.get("last_trade") or {}
                lq = row.get("last_quote") or {}
                ua = row.get("underlying_asset") or {}
                csym = str(det.get("ticker") or "").removeprefix("O:")
                ctype_raw = str(det.get("contract_type") or "").upper()
                if ctype_raw not in ("CALL", "PUT") or not csym:
                    continue
                ctype: Literal["CALL", "PUT"] = "CALL" if ctype_raw == "CALL" else "PUT"
                strike = float(det.get("strike_price") or 0.0)
                exp_s = str(det.get("expiration_date") or "")
                ns = int(lt.get("sip_timestamp") or 0)
                px = float(lt.get("price") or 0.0)
                sz = int(lt.get("size") or 0)
                vol = int(day.get("volume") or 0)
                execution = ns > 0 and px > 0 and sz > 0
                if not execution:
                    px = float(day.get("close") or px)
                    ns = int(day.get("last_updated") or ns)
                ts = datetime.fromtimestamp(ns / 1e9, tz=UTC) if ns > 0 else now
                trade_day = ts.astimezone(ET).date()
                previous = self._option_volumes.get(csym) if trade_day == trading_day else None
                if not execution:
                    sz = vol - (previous or 0)
                vwap_raw = day.get("vwap")
                vwap = float(vwap_raw) if vwap_raw and float(vwap_raw) > 0 else None
                oi = int(row.get("open_interest") or 0)
                if strike <= 0 or not exp_s or px <= 0:
                    continue
                try:
                    exp_d = date.fromisoformat(exp_s)
                except ValueError:
                    continue
                if trade_day == trading_day and vol > 0 and vol >= (previous or 0):
                    observed.add(csym)
                    self._option_volumes[csym] = vol
                if vol > 0:
                    self._day_ledger.record_contract(
                        symbol=spec.display,
                        contract_symbol=csym,
                        contract_type=ctype,
                        trade_day=trade_day,
                        trading_day=trading_day,
                        volume=vol,
                        price=px,
                        vwap=vwap,
                    )
                if sz <= 0:
                    continue
                if execution:
                    pid = _make_id("pgopt", csym, ns, px, sz)
                    activity = ActivityKind.EXECUTION
                else:
                    pid = _make_id("pgday", csym, trade_day, vol)
                    activity = (
                        ActivityKind.BACKFILL
                        if initial
                        or previous is None
                        or trade_day != trading_day
                        or csym not in previous_contracts
                        else ActivityKind.ESTIMATE
                    )
                if pid in self._seen_trade_ids:
                    continue
                self._seen_trade_ids.add(pid)
                out.append(
                    classify_option_print(
                        print_id=pid,
                        activity=activity,
                        symbol=spec.display,
                        source_symbol=spec.tape_symbol,
                        contract_symbol=csym,
                        contract_type=ctype,
                        strike=strike,
                        expiration=exp_d,
                        timestamp=ts,
                        price=px,
                        size=sz,
                        bid=float(lq["bid"]) if lq.get("bid") is not None else None,
                        ask=float(lq["ask"]) if lq.get("ask") is not None else None,
                        volume=vol,
                        open_interest=oi,
                        implied_volatility=row.get("implied_volatility"),
                        underlying_price=float(ua["price"]) if ua.get("price") else None,
                        today=trade_day,
                    )
                )
            self._continuity.finish(sym, now, observed)
            self._fallback.continuity.interrupt(sym)
            reports[sym] = PollReport(
                self.name, True, limited=bool(payload.get("next_url")), completed_at=now
            )
            snap = snapshots.get(spec.display)
            if snap is not None and rows:
                snap.daily_options = self._day_ledger.summary_for(spec.display, trading_day)
            return out

        batches = await asyncio.gather(*(_opts_for(s) for s in symbols))
        merged = [p for b in batches if b for p in b]
        missing = [s for s, batch in zip(symbols, batches, strict=True) if batch is None]
        if missing:
            for sym in missing:
                self._continuity.interrupt(sym)
            self._fallback.options_interval = self.options_interval
            self._fallback.seed_captured_option_volumes(self._option_volumes)
            fallback = await self._fallback.fetch_options_tape(missing, snapshots, initial=initial)
            reports.update(fallback.reports)
            merged.extend(fallback)
            for p in fallback:
                if p.timestamp.astimezone(ET).date() == resolve_trading_day():
                    self._option_volumes[p.contract_symbol] = max(
                        self._option_volumes.get(p.contract_symbol, 0), p.volume
                    )
        merged.sort(key=lambda p: (p.timestamp, p.premium), reverse=True)
        return OptionBatch(merged, reports)

    async def fetch_option_chain(
        self,
        symbol: str,
        expiration: date | None = None,
        snapshot: TickerSnapshot | None = None,
    ) -> OptionChainSnapshot | None:
        return await self._fallback.fetch_option_chain(
            symbol, expiration=expiration, snapshot=snapshot
        )
