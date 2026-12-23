"""Live Yahoo Finance WebSocket + REST provider (zero API key required)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import struct
import time
import urllib.parse
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime, timedelta
from datetime import time as wall_time
from pathlib import Path
from typing import Any, Literal

import httpx
import websockets

from tapewatch.classifier import (
    black_scholes_greeks,
    build_option_chain_snapshot,
    classify_option_print,
    classify_share_print,
)
from tapewatch.config import SymbolSpec, resolve_symbol
from tapewatch.feed import Continuity, OptionBatch, PollReport
from tapewatch.models import (
    ET,
    ActivityKind,
    DailyOptionsLedger,
    MarketSession,
    OptionChainLeg,
    OptionChainSnapshot,
    OptionPrint,
    ProviderHealth,
    SharePrint,
    TickerSnapshot,
    resolve_trading_day,
)
from tapewatch.providers.base import DataProvider

_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
_SESSION_CACHE = Path.home() / ".local" / "share" / "tapewatch" / "yahoo_session.json"


def _decode_yahoo_protobuf(raw_b64: str) -> dict[str, Any]:
    """Minimal zero-dependency wire decoder for Yahoo Finance streamer PricingData protobuf."""
    data = base64.b64decode(raw_b64)
    pos = 0
    n = len(data)
    out: dict[str, Any] = {}

    def read_varint() -> int:
        nonlocal pos
        shift = 0
        val = 0
        while pos < n:
            b = data[pos]
            pos += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                return val
            shift += 7
        return val

    def unzigzag(v: int) -> int:
        return (v >> 1) ^ -(v & 1)

    while pos < n:
        tag = read_varint()
        field_num = tag >> 3
        wire_type = tag & 0x07

        if wire_type == 0:  # varint / sint64
            raw_v = read_varint()
            if field_num == 3:
                out["time_ms"] = unzigzag(raw_v)
            elif field_num == 9:
                out["day_volume"] = unzigzag(raw_v)
            elif field_num == 27:
                out["last_size"] = unzigzag(raw_v)
            elif field_num == 29:
                out["bid_size"] = unzigzag(raw_v)
            elif field_num == 31:
                out["ask_size"] = unzigzag(raw_v)
            elif field_num == 5:
                out["market_hours"] = raw_v
        elif wire_type == 1:  # 64-bit fixed
            pos += 8
        elif wire_type == 2:  # length-delimited
            length = read_varint()
            chunk = data[pos : pos + length]
            pos += length
            if field_num == 1:
                out["id"] = chunk.decode("utf-8", errors="ignore")
        elif wire_type == 5:  # 32-bit float
            if pos + 4 <= n:
                fval = struct.unpack("<f", data[pos : pos + 4])[0]
                pos += 4
                if field_num == 2:
                    out["price"] = float(fval)
                elif field_num == 8:
                    out["change_pct"] = float(fval)
                elif field_num == 12:
                    out["change"] = float(fval)
                elif field_num == 28:
                    out["bid"] = float(fval)
                elif field_num == 30:
                    out["ask"] = float(fval)
            else:
                break
        else:
            break

    return out


def _map_session(state: str | None) -> MarketSession:
    s = (state or "").upper()
    if s == "PRE":
        return MarketSession.PRE
    if s == "REGULAR":
        return MarketSession.REGULAR
    if s in ("POST", "POSTPOST"):
        return MarketSession.POST
    return MarketSession.CLOSED


def _make_id(*parts: object) -> str:
    joined = "|".join(str(p) for p in parts)
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()[:16]


class YahooProvider(DataProvider):
    """Real-time Yahoo Finance WebSocket + REST quotes, 1m intraday tape, and options flow."""

    name = "yahoo"

    def __init__(self) -> None:
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(12.0, connect=6.0),
            follow_redirects=True,
            headers={"User-Agent": _UA},
        )
        self._crumb: str | None = None
        self._crumb_at: float = 0.0
        self._crumb_lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(6)
        self._load_cached_session()

        # Live delta trackers (auto-reset on ET trading-day rollover)
        self._provider_day: date | None = None
        self._prev_share_vol: dict[str, int] = {}
        self._prev_share_price: dict[str, float] = {}
        self._prev_ext_time: dict[str, int] = {}
        self._prev_opt_vol: dict[str, int] = {}
        self._seeded_opt_symbols: set[str] = set()
        self.continuity = Continuity()
        self._exp_ts_map: dict[tuple[str, date], int] = {}
        self._day_ledger = DailyOptionsLedger()
        self._ws_connected: bool = False

    def reset_for_new_day(self, trading_day: date) -> None:
        """Reset cumulative volume baselines & backfill flags on a new ET trading day."""
        self._provider_day = trading_day
        self._prev_share_vol.clear()
        self._prev_share_price.clear()
        self._prev_ext_time.clear()
        self._prev_opt_vol.clear()
        self._seeded_opt_symbols.clear()
        self.continuity = Continuity()
        self._day_ledger = DailyOptionsLedger()

    def _ensure_provider_day(self, trading_day: date) -> None:
        if self._provider_day is None:
            self._provider_day = trading_day
        elif trading_day > self._provider_day:
            self.reset_for_new_day(trading_day)

    def seed_captured_option_volumes(self, captured: dict[str, int]) -> None:
        """Seed max recorded contract volumes for today so wake/reload reconciles exact gaps."""
        for csym, vol in captured.items():
            if vol > 0:
                prev = self._prev_opt_vol.get(csym, 0)
                if vol > prev:
                    self._prev_opt_vol[csym] = vol

    @property
    def ws_connected(self) -> bool:
        return self._ws_connected

    async def close(self) -> None:
        await self._client.aclose()

    def _load_cached_session(self) -> None:
        try:
            if not _SESSION_CACHE.exists():
                return
            payload = json.loads(_SESSION_CACHE.read_text(encoding="utf-8"))
            saved_ts = float(payload.get("saved_at", 0.0))
            if (time.time() - saved_ts) > 1500.0:
                return
            crumb = str(payload.get("crumb") or "")
            cookies = payload.get("cookies") or {}
            if crumb and isinstance(cookies, dict) and cookies:
                for k, v in cookies.items():
                    self._client.cookies.set(str(k), str(v), domain=".yahoo.com")
                self._crumb = crumb
                self._crumb_at = time.monotonic()
        except Exception:
            pass

    def _save_cached_session(self, crumb: str) -> None:
        try:
            _SESSION_CACHE.parent.mkdir(parents=True, exist_ok=True)
            cookies = {k: v for k, v in self._client.cookies.items()}
            tmp = _SESSION_CACHE.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"crumb": crumb, "cookies": cookies, "saved_at": time.time()}),
                encoding="utf-8",
            )
            os.chmod(tmp, 0o600)
            os.replace(tmp, _SESSION_CACHE)
        except Exception:
            pass

    async def _ensure_crumb(self, force: bool = False) -> str:
        async with self._crumb_lock:
            now = time.monotonic()
            if not force and self._crumb and (now - self._crumb_at) < 1200.0:
                return self._crumb
            last_err: Exception | None = None
            for attempt in range(3):
                with contextlib.suppress(httpx.HTTPError):
                    await self._client.get("https://fc.yahoo.com")
                try:
                    resp = await self._client.get(
                        "https://query2.finance.yahoo.com/v1/test/getcrumb"
                    )
                    if resp.status_code == 429:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    resp.raise_for_status()
                    crumb = resp.text.strip()
                    if crumb and "<" not in crumb:
                        self._crumb = crumb
                        self._crumb_at = time.monotonic()
                        self._save_cached_session(crumb)
                        return crumb
                except httpx.HTTPError as exc:
                    last_err = exc
                    await asyncio.sleep(1.0 * (attempt + 1))
            raise RuntimeError(f"Failed to acquire Yahoo Finance session crumb: {last_err}")

    async def _get_json(self, url: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        for attempt in range(3):
            crumb = await self._ensure_crumb(force=(attempt > 0))
            query = dict(params or {})
            query["crumb"] = crumb
            try:
                resp = await self._client.get(url, params=query)
                if resp.status_code in (401, 403):
                    self._crumb = None
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                if resp.status_code == 429:
                    await asyncio.sleep(1.2 * (attempt + 1))
                    continue
                resp.raise_for_status()
                payload: dict[str, Any] = resp.json()
                return payload
            except (httpx.HTTPError, ValueError):
                if attempt == 2:
                    raise
                await asyncio.sleep(0.6 * (attempt + 1))
        raise RuntimeError(f"Yahoo request failed after retries: {url}")

    async def health_check(self, symbols: list[str]) -> ProviderHealth:
        t0 = time.monotonic()
        try:
            check_syms = symbols[:8] if symbols else ["SPY", "NVDA"]
            snaps, _ = await self.fetch_quotes(check_syms, {})
            opts = await self.fetch_options_tape(check_syms[:2], snaps, initial=True)
            dt_ms = round((time.monotonic() - t0) * 1000.0, 1)
            covered = sum(len(r.received) for r in opts.reports.values())
            requested = sum(len(r.requested) for r in opts.reports.values())
            complete = sum(r.ok and not r.partial for r in opts.reports.values())
            return ProviderHealth(
                provider=self.name,
                ok=len(snaps) == len(check_syms) and complete == len(opts.reports),
                latency_ms=dt_ms,
                message=(
                    f"Quotes {len(snaps)}/{len(check_syms)} tickers, "
                    f"complete chains {complete}/{len(opts.reports)} tickers, "
                    f"expiry coverage {covered}/{requested}"
                ),
                streaming=True,
                tickers_checked=len(snaps),
            )
        except Exception as exc:
            dt_ms = round((time.monotonic() - t0) * 1000.0, 1)
            return ProviderHealth(
                provider=self.name,
                ok=False,
                latency_ms=dt_ms,
                message=f"Yahoo check failed ({type(exc).__name__})",
                streaming=False,
                tickers_checked=0,
            )

    async def validate_symbol(self, symbol: str) -> tuple[bool, str]:
        spec = resolve_symbol(symbol)
        try:
            data = await self._get_json(
                "https://query2.finance.yahoo.com/v7/finance/quote",
                {"symbols": f"{spec.spot_symbol},{spec.tape_symbol}"},
            )
            results = data.get("quoteResponse", {}).get("result", [])
            valid = [
                r
                for r in results
                if r.get("symbol") in (spec.spot_symbol, spec.tape_symbol)
                and (r.get("regularMarketPrice") or 0) > 0
            ]
            if not valid:
                return False, f"Ticker '{spec.display}' not found on live market feed."
            name = valid[0].get("shortName") or valid[0].get("longName") or spec.display
            if spec.is_proxy:
                return True, f"{spec.display} ({name}) · tape via {spec.tape_symbol}"
            return True, f"{spec.display} ({name})"
        except Exception as exc:
            return False, f"Could not verify '{spec.display}': {exc}"

    async def fetch_quotes(
        self,
        symbols: list[str],
        existing: dict[str, TickerSnapshot],
    ) -> tuple[dict[str, TickerSnapshot], list[SharePrint]]:
        if not symbols:
            return {}, []

        specs: list[SymbolSpec] = [resolve_symbol(s) for s in symbols]
        query_syms = sorted({s.spot_symbol for s in specs} | {s.tape_symbol for s in specs})
        data = await self._get_json(
            "https://query2.finance.yahoo.com/v7/finance/quote",
            {"symbols": ",".join(query_syms)},
        )
        raw_map: dict[str, dict[str, Any]] = {
            r["symbol"]: r for r in data.get("quoteResponse", {}).get("result", []) if "symbol" in r
        }

        updated: dict[str, TickerSnapshot] = {}
        new_prints: list[SharePrint] = []
        now = datetime.now(UTC)
        self._ensure_provider_day(resolve_trading_day(now))

        for spec in specs:
            spot_q = raw_map.get(spec.spot_symbol) or raw_map.get(spec.tape_symbol)
            tape_q = raw_map.get(spec.tape_symbol) or spot_q
            if not spot_q or not tape_q:
                continue

            session = _map_session(tape_q.get("marketState") or spot_q.get("marketState"))
            spot_price, spot_chg, spot_chg_pct = _extract_active_price(spot_q, session)
            tape_price, _, _ = _extract_active_price(tape_q, session)
            if spot_price <= 0:
                continue
            prev_close = float(
                (spot_q.get("regularMarketPrice") if session == MarketSession.PRE else None)
                or spot_q.get("regularMarketPreviousClose")
                or spot_price
                or 0.0
            )

            bid = _pos_float(tape_q.get("bid"))
            ask = _pos_float(tape_q.get("ask"))
            bid_size = _pos_int(tape_q.get("bidSize"))
            ask_size = _pos_int(tape_q.get("askSize"))
            vol = int(tape_q.get("regularMarketVolume") or 0)

            prev_snap = existing.get(spec.display)
            snap = (
                prev_snap.model_copy(
                    update={
                        "spot_symbol": spec.spot_symbol,
                        "tape_symbol": spec.tape_symbol,
                        "is_proxy": spec.is_proxy,
                        "price": spot_price,
                        "prev_close": prev_close,
                        "change": spot_chg,
                        "change_pct": spot_chg_pct,
                        "bid": bid,
                        "ask": ask,
                        "bid_size": bid_size,
                        "ask_size": ask_size,
                        "volume": vol,
                        "session": session,
                        "updated_at": now,
                    }
                )
                if prev_snap is not None
                else TickerSnapshot(
                    symbol=spec.display,
                    spot_symbol=spec.spot_symbol,
                    tape_symbol=spec.tape_symbol,
                    is_proxy=spec.is_proxy,
                    price=spot_price,
                    prev_close=prev_close,
                    change=spot_chg,
                    change_pct=spot_chg_pct,
                    bid=bid,
                    ask=ask,
                    bid_size=bid_size,
                    ask_size=ask_size,
                    volume=vol,
                    session=session,
                    updated_at=now,
                )
            )
            updated[spec.display] = snap

            # Emit a live volume-delta share print when volume advances between REST polls,
            # or when extended-hours timestamp advances during PRE/POST (where Yahoo does not
            # increment regularMarketVolume).
            prev_vol = self._prev_share_vol.get(spec.tape_symbol)
            prev_px = self._prev_share_price.get(spec.tape_symbol)
            emitted_live = False
            if prev_vol is not None and vol < prev_vol:
                # Regular-session volume reset for a new trading day
                prev_vol = 0
            if prev_vol is not None and vol > prev_vol and tape_price > 0:
                delta = vol - prev_vol
                if delta > 0:
                    pr = classify_share_print(
                        activity=ActivityKind.ESTIMATE,
                        print_id=_make_id("q", spec.display, now.timestamp(), tape_price, delta),
                        symbol=spec.display,
                        source_symbol=spec.tape_symbol,
                        timestamp=now,
                        price=tape_price,
                        size=delta,
                        bid=bid,
                        ask=ask,
                        prev_price=prev_px,
                        session=session,
                        is_live=True,
                    )
                    new_prints.append(pr)
                    emitted_live = True

            if session in (MarketSession.PRE, MarketSession.POST) and tape_price > 0:
                ext_ts = int(
                    tape_q.get(
                        "preMarketTime" if session == MarketSession.PRE else "postMarketTime"
                    )
                    or 0
                )
                prev_ext = self._prev_ext_time.get(spec.tape_symbol)
                if ext_ts > 0:
                    self._prev_ext_time[spec.tape_symbol] = max(ext_ts, prev_ext or 0)
                if not emitted_live and prev_ext is not None and ext_ts > prev_ext:
                    pr = classify_share_print(
                        activity=ActivityKind.ESTIMATE,
                        print_id=_make_id("ext", spec.display, ext_ts, tape_price),
                        symbol=spec.display,
                        source_symbol=spec.tape_symbol,
                        timestamp=datetime.fromtimestamp(ext_ts, tz=UTC),
                        price=tape_price,
                        size=1,
                        bid=bid,
                        ask=ask,
                        prev_price=prev_px,
                        session=session,
                        is_live=True,
                        extra_tags=("EXT",),
                    )
                    new_prints.append(pr)

            self._prev_share_vol[spec.tape_symbol] = vol
            if tape_price > 0:
                self._prev_share_price[spec.tape_symbol] = tape_price

        return updated, new_prints

    async def fetch_initial_shares(
        self,
        symbols: list[str],
        snapshots: dict[str, TickerSnapshot],
    ) -> list[SharePrint]:
        async def _one(sym: str) -> list[SharePrint]:
            spec = resolve_symbol(sym)
            async with self._sem:
                try:
                    encoded = urllib.parse.quote(spec.tape_symbol, safe="")
                    url = f"https://query2.finance.yahoo.com/v8/finance/chart/{encoded}"
                    for period in ("1d", "5d"):
                        data = await self._get_json(
                            url, {"interval": "1m", "range": period, "includePrePost": "true"}
                        )
                        results = data.get("chart", {}).get("result") or []
                        if results and results[0].get("timestamp"):
                            break
                    else:
                        return []
                except Exception:
                    return []

            res = results[0]
            meta = res.get("meta", {})
            timestamps = res.get("timestamp") or []
            quotes = (res.get("indicators", {}).get("quote") or [{}])[0]
            opens = quotes.get("open") or []
            highs = quotes.get("high") or []
            lows = quotes.get("low") or []
            closes = quotes.get("close") or []
            volumes = quotes.get("volume") or []

            # Trading period boundaries for PRE / REGULAR / POST tagging
            tp = meta.get("currentTradingPeriod") or {}
            reg = tp.get("regular") or {}
            reg_start = int(reg.get("start") or 0)
            reg_end = int(reg.get("end") or 0)

            # Before a symbol's first print the daily chart can be empty. In a
            # multi-day response keep only the most recent session with valid prices.
            target_day = resolve_trading_day(datetime.now(UTC))
            latest_day = max(
                (
                    datetime.fromtimestamp(ts, ET).date()
                    for ts, close in zip(timestamps, closes, strict=False)
                    if close and close > 0
                ),
                default=None,
            )
            if latest_day is None or latest_day > target_day:
                return []
            prior = latest_day < target_day
            if reg_start and datetime.fromtimestamp(reg_start, ET).date() != latest_day:
                reg_start = int(datetime.combine(latest_day, wall_time(9, 30), ET).timestamp())
                reg_end = int(datetime.combine(latest_day, wall_time(16), ET).timestamp())

            pv_sum = 0.0
            v_sum = 0
            tail: list[tuple[int, float, float, int]] = []
            for ts, o, h, lo, c, v in zip(
                timestamps, opens, highs, lows, closes, volumes, strict=False
            ):
                if c is None or c <= 0 or datetime.fromtimestamp(ts, ET).date() != latest_day:
                    continue
                ts_i = int(ts)
                hi = float(h or c)
                lw = float(lo or c)
                op = float(o or c)
                cl = float(c)
                vol_i = int(v or 0)
                if vol_i > 0:
                    pv_sum += ((hi + lw + cl) / 3.0) * vol_i
                    v_sum += vol_i
                    tail.append((ts_i, op, cl, vol_i))
                elif (reg_start and ts_i < reg_start) or (reg_end and ts_i >= reg_end):
                    # Extended-hours minute bars can omit volume.
                    tail.append((ts_i, op, cl, 1))

            snap = snapshots.get(spec.display)
            if not prior and snap is not None and v_sum > 0:
                snap.vwap = round(pv_sum / v_sum, 4)

            prints: list[SharePrint] = []
            prev_c: float | None = None
            for ts, op, cl, vol_i in tail:
                if reg_start and ts < reg_start:
                    sess = MarketSession.PRE
                elif reg_end and ts >= reg_end:
                    sess = MarketSession.POST
                else:
                    sess = MarketSession.REGULAR

                # Avoid using stale end-of-day NBBO against historical earlier bars;
                # use tick/bar-open direction so historical prints are classified honestly.
                pr = classify_share_print(
                    print_id=_make_id("bar", spec.display, ts, cl, vol_i),
                    symbol=spec.display,
                    source_symbol=spec.tape_symbol,
                    timestamp=datetime.fromtimestamp(ts, tz=UTC),
                    price=cl,
                    size=vol_i,
                    bid=None,
                    ask=None,
                    prev_price=prev_c,
                    bar_open=op,
                    session=sess,
                    is_live=False,
                    extra_tags=("1M", f"{latest_day:%m/%d}") if prior else ("1M",),
                )
                prints.append(pr)
                prev_c = cl

            if tail and not prior:
                self._prev_share_price[spec.tape_symbol] = tail[-1][2]
            return prints

        batches = await asyncio.gather(*(_one(s) for s in symbols))
        merged = [p for batch in batches for p in batch]
        merged.sort(key=lambda p: p.timestamp, reverse=True)
        return merged

    async def fetch_options_tape(
        self,
        symbols: list[str],
        snapshots: dict[str, TickerSnapshot],
        initial: bool = False,
    ) -> OptionBatch:
        now = datetime.now(UTC)
        reports = {symbol: PollReport(self.name, False) for symbol in symbols}
        # Keep only contracts that actually traded recently (last 4 days covers weekends/holidays)
        fresh_cutoff = int((now - timedelta(days=4)).timestamp())

        async def _one(sym: str) -> list[OptionPrint]:
            spec = resolve_symbol(sym)
            async with self._sem:
                try:
                    encoded = urllib.parse.quote(spec.tape_symbol, safe="")
                    data = await self._get_json(
                        f"https://query2.finance.yahoo.com/v7/finance/options/{encoded}"
                    )
                except Exception:
                    return []

            results = data.get("optionChain", {}).get("result") or []
            if not results:
                return []
            res = results[0]
            quote = res.get("quote") or {}
            spot = float(
                quote.get("regularMarketPrice")
                or (
                    snapshots[spec.display].price
                    if spec.display in snapshots and not spec.is_proxy
                    else 0.0
                )
                or 0.0
            )
            reg_ts = int(quote.get("regularMarketTime") or 0)
            reg_day = datetime.fromtimestamp(reg_ts, tz=ET).date() if reg_ts > 0 else None
            trading_day = resolve_trading_day(now, reg_day)
            self._ensure_provider_day(trading_day)
            prev_session_day = reg_day if (reg_day is not None and reg_day < trading_day) else None

            option_sets = list(res.get("options") or [])
            exp_dates: list[int] = res.get("expirationDates") or []

            # Fetch up to 6 near-term expirations on initial/reconcile passes (4 on routine polls)
            # so current trading day Put vs Call totals and history cover 0DTE, weekly, & monthly.
            max_exps = 6 if initial else 4
            targets = list(dict.fromkeys(exp_dates[:max_exps]))
            if len(targets) > 1:
                encoded = urllib.parse.quote(spec.tape_symbol, safe="")

                async def _fetch_exp(exp_ts_val: int) -> list[dict[str, Any]]:
                    async with self._sem:
                        try:
                            d_exp = await self._get_json(
                                f"https://query2.finance.yahoo.com/v7/finance/options/{encoded}",
                                {"date": str(exp_ts_val)},
                            )
                            r_exp = d_exp.get("optionChain", {}).get("result") or []
                            if r_exp and r_exp[0].get("options"):
                                return [
                                    row
                                    for row in r_exp[0]["options"]
                                    if row.get("expirationDate") == exp_ts_val
                                ]
                        except Exception:
                            pass
                        return []

                extra_sets = await asyncio.gather(*(_fetch_exp(e) for e in targets[1:]))
                for extra in extra_sets:
                    option_sets.extend(extra)

            # An HTTP 200 with an empty or unrelated chain is still a missed expiry.
            by_expiry = {
                row["expirationDate"]: row
                for row in option_sets
                if row.get("expirationDate")
                and (not targets or row["expirationDate"] in targets)
                and any(
                    c.get("contractSymbol") and c.get("strike")
                    for side in ("calls", "puts")
                    for c in row.get(side) or []
                )
            }
            requested = tuple(datetime.fromtimestamp(ts, UTC).date() for ts in targets or by_expiry)
            received = tuple(datetime.fromtimestamp(ts, UTC).date() for ts in by_expiry)
            completed = datetime.now(UTC)
            reports[sym] = PollReport(
                self.name, bool(received), requested, received, completed_at=completed
            )
            if not received:
                return []
            previous = self.continuity.start(sym, completed, self.options_interval)
            observed: set[str] = set()
            already_seeded = spec.tape_symbol in self._seeded_opt_symbols
            do_backfill = initial or not already_seeded
            out_prints: list[OptionPrint] = []
            today_candidates: list[tuple[int, float, OptionPrint]] = []
            prior_candidates: list[tuple[int, float, OptionPrint]] = []

            for opt_set in by_expiry.values():
                exp_ts = int(opt_set.get("expirationDate") or 0)
                if exp_ts <= 0:
                    continue
                exp_day = datetime.fromtimestamp(exp_ts, tz=UTC).date()
                for ctype_str, raw_list in (
                    ("CALL", opt_set.get("calls") or []),
                    ("PUT", opt_set.get("puts") or []),
                ):
                    ctype: Literal["CALL", "PUT"] = "CALL" if ctype_str == "CALL" else "PUT"
                    for c in raw_list:
                        csym = str(c.get("contractSymbol") or "")
                        vol = int(c.get("volume") or 0)
                        oi = int(c.get("openInterest") or 0)
                        last_px = _pos_float(c.get("lastPrice"))
                        strike = _pos_float(c.get("strike"))
                        trade_ts = int(c.get("lastTradeDate") or 0)
                        if (
                            csym
                            and c.get("volume") == 0
                            and self._prev_opt_vol.setdefault(csym, 0) == 0
                        ):
                            observed.add(csym)
                        if not csym or vol <= 0 or last_px is None or strike is None:
                            continue

                        trade_day = (
                            datetime.fromtimestamp(trade_ts, tz=ET).date() if trade_ts > 0 else None
                        )
                        # Record every active contract into the strict current-trading-day ledger
                        # BEFORE any table backfill selection runs.
                        if trade_day is not None:
                            self._day_ledger.record_contract(
                                symbol=spec.display,
                                contract_symbol=csym,
                                contract_type=ctype,
                                trade_day=trade_day,
                                trading_day=trading_day,
                                volume=vol,
                                price=last_px,
                                prev_session_day=prev_session_day,
                            )

                        if trade_ts < fresh_cutoff:
                            continue

                        bid = _nonneg_float(c.get("bid"))
                        ask = _pos_float(c.get("ask"))
                        iv = _nonneg_float(c.get("impliedVolatility"))

                        is_today_trade = trade_day == trading_day
                        prev_vol = self._prev_opt_vol.get(csym) if is_today_trade else None
                        if is_today_trade and vol >= (prev_vol or 0):
                            # A correction below the high-water mark breaks continuity.
                            observed.add(csym)
                            self._prev_opt_vol[csym] = vol

                        # A reconciliation gap has no reliable intraday timing.
                        if prev_vol is not None and vol > prev_vol:
                            delta = vol - prev_vol
                            gap = do_backfill or csym not in previous
                            pr = classify_option_print(
                                print_id=_make_id("optlive", csym, trade_ts, vol),
                                symbol=spec.display,
                                source_symbol=spec.tape_symbol,
                                contract_symbol=csym,
                                contract_type=ctype,
                                strike=strike,
                                expiration=exp_day,
                                timestamp=datetime.fromtimestamp(trade_ts, tz=UTC)
                                if gap
                                else completed,
                                price=last_px,
                                size=delta,
                                bid=bid,
                                ask=ask,
                                volume=vol,
                                open_interest=oi,
                                implied_volatility=iv,
                                underlying_price=spot if spot > 0 else None,
                                today=trading_day,
                                is_live=not gap,
                                activity=ActivityKind.ESTIMATE,
                            )
                            out_prints.append(pr)
                        elif prev_vol is None and (do_backfill or is_today_trade):
                            # During pre-market, Yahoo resets/gaps option bid/ask for the new day
                            # while lastPrice is still from the prior session; avoid misclassifying
                            # prior-day fills against a next-session indicative quote.
                            hist_bid = bid
                            hist_ask = ask
                            sym_snap = snapshots.get(spec.display)
                            is_pre_session = (
                                sym_snap is not None and sym_snap.session == MarketSession.PRE
                            )
                            if trade_day is not None and trade_day < trading_day and is_pre_session:
                                hist_bid = None
                                hist_ask = None

                            # Keep ALL contracts that traded today (including smaller tickers like
                            # XTND / ONDS); only apply liquidity filters to prior-day context.
                            if not is_today_trade:
                                if spot > 0 and abs(strike - spot) / spot > 0.35 and vol < 500:
                                    continue
                                if vol < 10 and (vol * last_px * 100.0) < 2_500.0:
                                    continue

                            pr = classify_option_print(
                                print_id=_make_id("opt", csym, trade_ts, vol),
                                symbol=spec.display,
                                source_symbol=spec.tape_symbol,
                                contract_symbol=csym,
                                contract_type=ctype,
                                strike=strike,
                                expiration=exp_day,
                                timestamp=datetime.fromtimestamp(trade_ts, tz=UTC),
                                price=last_px,
                                size=vol,
                                bid=hist_bid,
                                ask=hist_ask,
                                volume=vol,
                                open_interest=oi,
                                implied_volatility=iv,
                                underlying_price=spot if spot > 0 else None,
                                today=trade_day or trading_day,
                                is_live=False,
                            )
                            if is_today_trade:
                                today_candidates.append((trade_ts, pr.premium, pr))
                            else:
                                prior_candidates.append((trade_ts, pr.premium, pr))

            snap = snapshots.get(spec.display)
            if snap is not None:
                snap.daily_options = self._day_ledger.summary_for(spec.display, trading_day)

            self._seeded_opt_symbols.add(spec.tape_symbol)
            self.continuity.finish(sym, completed, observed)
            if do_backfill or today_candidates:
                if today_candidates:
                    # Keep 100% of every contract traded today across the scanned expirations
                    out_prints.extend(pr for _, _, pr in today_candidates)
                elif prior_candidates:
                    by_recent = sorted(prior_candidates, key=lambda x: (x[0], x[1]), reverse=True)[
                        :20
                    ]
                    by_prem = sorted(prior_candidates, key=lambda x: x[1], reverse=True)[:12]
                    picked_prior: dict[str, OptionPrint] = {}
                    for _, _, pr in by_recent + by_prem:
                        picked_prior[pr.id] = pr
                    out_prints.extend(picked_prior.values())

            return out_prints

        async def _poll(sym: str) -> list[OptionPrint]:
            try:
                return await _one(sym)
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
                # A malformed response for one symbol must not discard the other batches.
                reports[sym] = PollReport(self.name, False)
                return []
            finally:
                if not reports[sym].ok:
                    self.continuity.interrupt(sym)

        batches = await asyncio.gather(*(_poll(s) for s in symbols))
        merged = [p for batch in batches for p in batch]
        merged.sort(key=lambda p: (p.timestamp, p.premium), reverse=True)
        return OptionBatch(merged, reports)

    async def fetch_option_chain(
        self,
        symbol: str,
        expiration: date | None = None,
        snapshot: TickerSnapshot | None = None,
    ) -> OptionChainSnapshot | None:
        """Fetch complete live options chain (all strikes & Greeks) for one symbol & expiry."""
        spec = resolve_symbol(symbol)
        encoded = urllib.parse.quote(spec.tape_symbol, safe="")
        params: dict[str, str] | None = None
        if expiration is not None:
            exp_ts = self._exp_ts_map.get((spec.tape_symbol, expiration))
            if exp_ts is not None:
                params = {"date": str(exp_ts)}

        async with self._sem:
            data = await self._get_json(
                f"https://query2.finance.yahoo.com/v7/finance/options/{encoded}",
                params,
            )

        results = data.get("optionChain", {}).get("result") or []
        if not results:
            return None
        res = results[0]
        exp_timestamps: list[int] = [
            int(e) for e in (res.get("expirationDates") or []) if int(e) > 0
        ]
        expirations: list[date] = []
        for ts_val in exp_timestamps:
            d_val = datetime.fromtimestamp(ts_val, tz=UTC).date()
            self._exp_ts_map[(spec.tape_symbol, d_val)] = ts_val
            expirations.append(d_val)

        # If caller requested a specific expiration not yet cached in _exp_ts_map, refetch it now
        if expiration is not None and params is None:
            mapped_ts = self._exp_ts_map.get((spec.tape_symbol, expiration))
            if mapped_ts is not None:
                async with self._sem:
                    data = await self._get_json(
                        f"https://query2.finance.yahoo.com/v7/finance/options/{encoded}",
                        {"date": str(mapped_ts)},
                    )
                results = data.get("optionChain", {}).get("result") or []
                if not results:
                    return None
                res = results[0]

        option_sets = res.get("options") or []
        if not option_sets:
            return None

        opt_set = option_sets[0]
        exp_ts_cur = int(opt_set.get("expirationDate") or 0)
        if exp_ts_cur <= 0:
            return None
        exp_day = datetime.fromtimestamp(exp_ts_cur, tz=UTC).date()

        quote = res.get("quote") or {}
        sess = _map_session(quote.get("marketState"))
        q_px, _, q_pct = _extract_active_price(quote, sess)
        spot = (
            q_px
            if q_px > 0
            else (
                snapshot.price
                if (snapshot is not None and not spec.is_proxy and snapshot.price > 0)
                else 0.0
            )
        )
        spot_pct = q_pct if q_px > 0 else (snapshot.change_pct if snapshot is not None else 0.0)

        today_et = resolve_trading_day(datetime.now(UTC))
        dte = max(0, (exp_day - today_et).days)

        def _parse_legs(
            raw_list: list[dict[str, Any]], ctype: Literal["CALL", "PUT"]
        ) -> list[OptionChainLeg]:
            legs: list[OptionChainLeg] = []
            for c in raw_list:
                csym = str(c.get("contractSymbol") or "")
                strike = _pos_float(c.get("strike"))
                if not csym or strike is None:
                    continue
                last_px = _nonneg_float(c.get("lastPrice")) or 0.0
                bid = _nonneg_float(c.get("bid"))
                ask = _nonneg_float(c.get("ask"))
                vol = int(c.get("volume") or 0)
                oi = int(c.get("openInterest") or 0)
                iv = _nonneg_float(c.get("impliedVolatility"))
                chg = float(c.get("change") or 0.0)
                chg_pct = float(c.get("percentChange") or 0.0)
                itm = bool(c.get("inTheMoney", False))
                tr_ts = int(c.get("lastTradeDate") or 0)
                last_trade = datetime.fromtimestamp(tr_ts, tz=UTC) if tr_ts > 0 else None
                delta, gamma, theta = black_scholes_greeks(
                    spot=spot,
                    strike=strike,
                    dte=dte,
                    iv=iv,
                    contract_type=ctype,
                )
                legs.append(
                    OptionChainLeg(
                        contract_symbol=csym,
                        contract_type=ctype,
                        strike=strike,
                        expiration=exp_day,
                        last=last_px,
                        bid=bid,
                        ask=ask,
                        change=chg,
                        change_pct=chg_pct,
                        volume=vol,
                        open_interest=oi,
                        implied_volatility=iv,
                        in_the_money=itm,
                        delta=delta,
                        gamma=gamma,
                        theta=theta,
                        last_trade_ts=last_trade,
                    )
                )
            return legs

        calls = _parse_legs(opt_set.get("calls") or [], "CALL")
        puts = _parse_legs(opt_set.get("puts") or [], "PUT")
        if not calls and not puts:
            return None

        return build_option_chain_snapshot(
            symbol=spec.display,
            source_symbol=spec.tape_symbol,
            spot_price=spot,
            spot_change_pct=spot_pct,
            expiration=exp_day,
            expirations=expirations or [exp_day],
            calls=calls,
            puts=puts,
            today=today_et,
        )

    async def stream_live_shares(
        self,
        get_symbols: Callable[[], list[str]],
        get_snapshots: Callable[[], dict[str, TickerSnapshot]],
    ) -> AsyncIterator[tuple[TickerSnapshot | None, SharePrint | None]]:
        """Stream live tick updates from Yahoo Finance WebSocket with auto-reconnect."""
        backoff = 1.5
        while True:
            symbols = get_symbols()
            if not symbols:
                await asyncio.sleep(2.0)
                continue

            specs = [resolve_symbol(s) for s in symbols]
            sub_syms = sorted({s.spot_symbol for s in specs} | {s.tape_symbol for s in specs})
            tape_to_displays: dict[str, list[SymbolSpec]] = {}
            spot_to_displays: dict[str, list[SymbolSpec]] = {}
            for sp in specs:
                tape_to_displays.setdefault(sp.tape_symbol, []).append(sp)
                spot_to_displays.setdefault(sp.spot_symbol, []).append(sp)

            try:
                async with websockets.connect(
                    "wss://streamer.finance.yahoo.com/?version=2",
                    ping_interval=20,
                    ping_timeout=20,
                    additional_headers={"User-Agent": _UA},
                ) as ws:
                    self._ws_connected = True
                    backoff = 1.5
                    await ws.send(json.dumps({"subscribe": sub_syms}))
                    subscribed = set(sub_syms)

                    while True:
                        # Sync subscriptions if user added/removed tickers
                        latest_specs = [resolve_symbol(s) for s in get_symbols()]
                        latest_set = {s.spot_symbol for s in latest_specs} | {
                            s.tape_symbol for s in latest_specs
                        }
                        if latest_set != subscribed:
                            to_add = sorted(latest_set - subscribed)
                            to_rem = sorted(subscribed - latest_set)
                            if to_rem:
                                await ws.send(json.dumps({"unsubscribe": to_rem}))
                            if to_add:
                                await ws.send(json.dumps({"subscribe": to_add}))
                            subscribed = latest_set
                            tape_to_displays.clear()
                            spot_to_displays.clear()
                            for sp in latest_specs:
                                tape_to_displays.setdefault(sp.tape_symbol, []).append(sp)
                                spot_to_displays.setdefault(sp.spot_symbol, []).append(sp)

                        try:
                            raw_msg = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except TimeoutError:
                            continue

                        if not isinstance(raw_msg, str):
                            continue
                        try:
                            # v2 wraps protobuf base64 in JSON {"type":"pricing","message":"..."}
                            if raw_msg.startswith("{"):
                                wrapper = json.loads(raw_msg)
                                b64 = wrapper.get("message")
                                if not isinstance(b64, str):
                                    continue
                            else:
                                b64 = raw_msg
                            tick = _decode_yahoo_protobuf(b64)
                        except Exception:
                            continue

                        tick_id = tick.get("id")
                        price = tick.get("price")
                        if not tick_id or not price or price <= 0:
                            continue

                        ts_ms = tick.get("time_ms")
                        ts = (
                            datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
                            if ts_ms and ts_ms > 1_000_000_000_000
                            else datetime.now(UTC)
                        )
                        snaps = get_snapshots()

                        # Update spot snapshot(s)
                        for sp in spot_to_displays.get(tick_id, []):
                            snap = snaps.get(sp.display)
                            if snap is not None:
                                upd: dict[str, Any] = {"price": price, "updated_at": ts}
                                if "change" in tick:
                                    upd["change"] = tick["change"]
                                if "change_pct" in tick:
                                    upd["change_pct"] = tick["change_pct"]
                                if not sp.is_proxy:
                                    if tick.get("bid", 0) > 0:
                                        upd["bid"] = tick["bid"]
                                    if tick.get("ask", 0) > 0:
                                        upd["ask"] = tick["ask"]
                                    if tick.get("day_volume", 0) > 0:
                                        upd["volume"] = tick["day_volume"]
                                yield (snap.model_copy(update=upd), None)

                        # Emit real-time share print(s) on tape symbol tick
                        self._ensure_provider_day(resolve_trading_day(ts))
                        for sp in tape_to_displays.get(tick_id, []):
                            snap = snaps.get(sp.display)
                            day_vol = int(tick.get("day_volume") or 0)
                            last_size = int(tick.get("last_size") or 0)
                            prev_vol = self._prev_share_vol.get(tick_id)
                            prev_px = self._prev_share_price.get(tick_id)
                            sess = snap.session if snap else MarketSession.REGULAR

                            trade_size = 0
                            if day_vol > 0:
                                if prev_vol is not None and day_vol < prev_vol:
                                    # New trading day volume reset!
                                    prev_vol = 0
                                if prev_vol is not None and day_vol > prev_vol:
                                    trade_size = day_vol - prev_vol
                                elif prev_vol is None and last_size > 0:
                                    trade_size = last_size
                                self._prev_share_vol[tick_id] = day_vol
                            elif (
                                sess in (MarketSession.PRE, MarketSession.POST)
                                and prev_px is not None
                                and abs(price - prev_px) > 1e-6
                            ):
                                # Extended hours (Yahoo keeps day_volume=0/frozen); emit only on
                                # real price movement rather than duplicate quote heartbeats.
                                trade_size = last_size if last_size > 0 else 1

                            self._prev_share_price[tick_id] = price

                            if trade_size > 0:
                                bid = _pos_float(tick.get("bid")) or (snap.bid if snap else None)
                                ask = _pos_float(tick.get("ask")) or (snap.ask if snap else None)
                                pr = classify_share_print(
                                    activity=ActivityKind.ESTIMATE,
                                    print_id=_make_id(
                                        "ws", sp.display, ts.timestamp(), price, trade_size
                                    ),
                                    symbol=sp.display,
                                    source_symbol=sp.tape_symbol,
                                    timestamp=ts,
                                    price=price,
                                    size=trade_size,
                                    bid=bid,
                                    ask=ask,
                                    prev_price=prev_px,
                                    session=sess,
                                    is_live=True,
                                    extra_tags=("WS",),
                                )
                                yield (None, pr)
            except asyncio.CancelledError:
                self._ws_connected = False
                raise
            except Exception:
                self._ws_connected = False
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.8, 30.0)


def _extract_active_price(q: dict[str, Any], session: MarketSession) -> tuple[float, float, float]:
    if session == MarketSession.POST and (q.get("postMarketPrice") or 0) > 0:
        px = float(q["postMarketPrice"])
        prev = float(q.get("regularMarketPreviousClose") or px)
        chg = px - prev
        pct = (chg / prev * 100.0) if prev > 0 else 0.0
        return px, chg, pct
    if session == MarketSession.PRE and (q.get("preMarketPrice") or 0) > 0:
        px = float(q["preMarketPrice"])
        # During PRE, regularMarketPrice is yesterday's close (previousClose is 2 days ago).
        prev = float(q.get("regularMarketPrice") or q.get("regularMarketPreviousClose") or px)
        chg = px - prev
        pct = (chg / prev * 100.0) if prev > 0 else 0.0
        return px, chg, pct
    px = float(q.get("regularMarketPrice") or 0.0)
    chg = float(q.get("regularMarketChange") or 0.0)
    pct = float(q.get("regularMarketChangePercent") or 0.0)
    return px, chg, pct


def _pos_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
        return f if f > 0.0 else None
    except (TypeError, ValueError):
        return None


def _nonneg_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
        return f if f >= 0.0 else None
    except (TypeError, ValueError):
        return None


def _pos_int(v: Any) -> int | None:
    if v is None:
        return None
    try:
        i = int(v)
        return i if i > 0 else None
    except (TypeError, ValueError):
        return None
