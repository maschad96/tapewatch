"""Strict domain models for equities shares tape, options tape, and flow analytics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ET = ZoneInfo("America/New_York")


def resolve_trading_day(
    now: datetime | None = None,
    regular_market_day: date | None = None,
) -> date:
    """Return the active US equities/options trading date (ET).

    - On weekdays (Mon-Fri), always returns today's ET calendar date so stale
      prior-day option volume never pollutes the current trading day.
    - On weekends (Sat-Sun), returns the most recent regular session date
      (from ``regular_market_day`` when available, otherwise last Friday).
    """
    now_et = (now or datetime.now(UTC)).astimezone(ET)
    today_et = now_et.date()
    if today_et.weekday() < 5:
        return today_et
    if regular_market_day is not None and regular_market_day <= today_et:
        return regular_market_day
    days_since_fri = today_et.weekday() - 4
    return today_et - timedelta(days=days_since_fri)


class Sentiment(StrEnum):
    STRONG_BULL = "STRONG_BULL"
    BULLISH = "BULLISH"
    NEUTRAL = "NEUTRAL"
    BEARISH = "BEARISH"
    STRONG_BEAR = "STRONG_BEAR"

    @property
    def is_bullish(self) -> bool:
        return self in (Sentiment.BULLISH, Sentiment.STRONG_BULL)

    @property
    def is_bearish(self) -> bool:
        return self in (Sentiment.BEARISH, Sentiment.STRONG_BEAR)

    @property
    def short_label(self) -> str:
        return {
            Sentiment.STRONG_BULL: "▲▲BULL",
            Sentiment.BULLISH: "▲ BULL",
            Sentiment.NEUTRAL: "· NEUT",
            Sentiment.BEARISH: "▼ BEAR",
            Sentiment.STRONG_BEAR: "▼▼BEAR",
        }[self]


class TradeSide(StrEnum):
    ABOVE_ASK = "AA"
    AT_ASK = "ASK"
    MID = "MID"
    AT_BID = "BID"
    BELOW_BID = "BB"
    UPTICK = "UP"
    DOWNTICK = "DN"


class SentimentFilter(StrEnum):
    ALL = "ALL"
    BULLISH = "BULLISH"
    BEARISH = "BEARISH"
    UNUSUAL = "UNUSUAL"
    WHALE = "WHALE"


class MarketSession(StrEnum):
    PRE = "PRE"
    REGULAR = "OPEN"
    POST = "POST"
    CLOSED = "CLOSED"


class ActivityKind(StrEnum):
    EXECUTION = "EXEC"
    ESTIMATE = "EST"
    BACKFILL = "HIST"
    UNKNOWN = "UNK"

    @property
    def description(self) -> str:
        return {
            ActivityKind.EXECUTION: "Individual execution",
            ActivityKind.ESTIMATE: "Estimated volume update",
            ActivityKind.BACKFILL: "Historical aggregate",
            ActivityKind.UNKNOWN: "Legacy record · origin unknown",
        }[self]


class TapePrint(BaseModel):
    """The source of an observation survives cache hydration and replay."""

    model_config = ConfigDict(frozen=True)

    id: str
    symbol: str = Field(..., min_length=1, max_length=12)
    source_symbol: str = Field(..., min_length=1, max_length=12)
    timestamp: datetime
    price: float = Field(..., gt=0.0)
    size: int = Field(..., ge=1)
    bid: float | None = Field(default=None, ge=0.0)
    ask: float | None = Field(default=None, ge=0.0)
    side: TradeSide
    sentiment: Sentiment
    tags: tuple[str, ...] = ()
    reason: str = ""
    is_live: bool = True
    activity: ActivityKind = ActivityKind.UNKNOWN

    @model_validator(mode="before")
    @classmethod
    def _normalize_origin(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        kind = data.get("activity", ActivityKind.UNKNOWN)
        if not data.get("is_live", True):
            kind = ActivityKind.BACKFILL
        if kind == ActivityKind.EXECUTION:
            return data
        # Pre-scanner caches tagged large cumulative volume as a single whale.
        # Never infer an execution from a missing source or an old live flag.
        clean = dict(data)
        clean["activity"] = kind
        clean["tags"] = tuple(
            t for t in data.get("tags", ()) if t not in ("WHALE", "SWEEP", "BLOCK")
        )
        if kind == ActivityKind.BACKFILL:
            clean["is_live"] = False
        if "activity" not in data:
            clean["reason"] = "Legacy activity · execution details unavailable"
        return clean

    @field_validator("timestamp")
    @classmethod
    def _ensure_utc(cls, v: datetime) -> datetime:
        return v.replace(tzinfo=UTC) if v.tzinfo is None else v.astimezone(UTC)

    @property
    def is_observation(self) -> bool:
        return self.is_live and self.activity in (ActivityKind.EXECUTION, ActivityKind.ESTIMATE)

    @property
    def display_symbol(self) -> str:
        return self.symbol if self.symbol == self.source_symbol else self.symbol + "*"

    @property
    def is_whale(self) -> bool:
        return self.is_live and self.activity == ActivityKind.EXECUTION and "WHALE" in self.tags


class SharePrint(TapePrint):
    """A shares tape observation with order-flow classification."""

    notional: float = Field(..., ge=0.0)
    session: MarketSession = MarketSession.REGULAR

    @property
    def is_unusual(self) -> bool:
        return any(t in self.tags for t in ("WHALE", "BLOCK", "SWEEP"))


class OptionPrint(TapePrint):
    """An option observation. Size is incremental, volume is cumulative."""

    contract_symbol: str = Field(..., min_length=4, max_length=32)
    contract_type: Literal["CALL", "PUT"]
    strike: float = Field(..., gt=0.0)
    expiration: date
    dte: int = Field(..., ge=0)
    premium: float = Field(..., ge=0.0)
    volume: int = Field(..., ge=0)
    open_interest: int = Field(..., ge=0)
    implied_volatility: float | None = Field(default=None, ge=0.0)
    underlying_price: float | None = Field(default=None, gt=0.0)

    @property
    def contract_label(self) -> str:
        exp_str = self.expiration.strftime("%m/%d")
        strike_str = f"{self.strike:.3f}".rstrip("0").rstrip(".")
        cp = "C" if self.contract_type == "CALL" else "P"
        return f"{exp_str} {strike_str}{cp}"

    @property
    def is_unusual(self) -> bool:
        return any(t in self.tags for t in ("WHALE", "SWEEP", "UNUSUAL"))


class DailyOptionsSummary(BaseModel):
    """Current trading day Put vs Call totals (trade count, contracts, and dollar notional)."""

    trading_day: date
    estimated: bool = False
    put_trades: int = 0
    put_contracts: int = 0
    put_dollars: float = 0.0
    call_trades: int = 0
    call_contracts: int = 0
    call_dollars: float = 0.0

    # Optional previous completed session reference (shown dimmed during pre-market before 9:30 ET)
    prev_day: date | None = None
    prev_put_trades: int = 0
    prev_put_dollars: float = 0.0
    prev_call_trades: int = 0
    prev_call_dollars: float = 0.0

    @property
    def has_current_day_flow(self) -> bool:
        return (self.put_trades + self.call_trades) > 0 or (
            self.put_dollars + self.call_dollars
        ) > 0.0

    @property
    def has_prev_day_flow(self) -> bool:
        return self.prev_day is not None and (
            (self.prev_put_trades + self.prev_call_trades) > 0
            or (self.prev_put_dollars + self.prev_call_dollars) > 0.0
        )

    @property
    def put_call_dollar_ratio(self) -> float | None:
        if self.call_dollars <= 0:
            return None
        return self.put_dollars / self.call_dollars

    @classmethod
    def combine(
        cls,
        summaries: list[DailyOptionsSummary],
        default_day: date | None = None,
    ) -> DailyOptionsSummary:
        target = default_day or resolve_trading_day()
        valid = [s for s in summaries if s.trading_day == target]
        if not valid and summaries:
            target = max(s.trading_day for s in summaries)
            valid = [s for s in summaries if s.trading_day == target]
        prev_days = [s.prev_day for s in valid if s.prev_day is not None]
        latest_prev = max(prev_days) if prev_days else None
        return cls(
            trading_day=target,
            estimated=any(s.estimated for s in valid),
            put_trades=sum(s.put_trades for s in valid),
            put_contracts=sum(s.put_contracts for s in valid),
            put_dollars=round(sum(s.put_dollars for s in valid), 2),
            call_trades=sum(s.call_trades for s in valid),
            call_contracts=sum(s.call_contracts for s in valid),
            call_dollars=round(sum(s.call_dollars for s in valid), 2),
            prev_day=latest_prev,
            prev_put_trades=sum(s.prev_put_trades for s in valid if s.prev_day == latest_prev),
            prev_put_dollars=round(
                sum(s.prev_put_dollars for s in valid if s.prev_day == latest_prev), 2
            ),
            prev_call_trades=sum(s.prev_call_trades for s in valid if s.prev_day == latest_prev),
            prev_call_dollars=round(
                sum(s.prev_call_dollars for s in valid if s.prev_day == latest_prev), 2
            ),
        )


@dataclass
class _ContractDayEntry:
    contract_type: Literal["CALL", "PUT"]
    last_volume: int
    dollars: float
    trades: int


class DailyOptionsLedger:
    """Zero-double-counting per-contract ledger for current trading day Put vs Call totals.

    Tracks each active option contract traded on ``trading_day`` (ET), increments trade counts
    and dollar notional incrementally on live intraday volume deltas, and resets automatically
    when the ET trading date rolls over.
    """

    def __init__(self) -> None:
        self._day: date | None = None
        self._entries: dict[str, dict[str, _ContractDayEntry]] = {}
        self._prev_day: dict[str, date] = {}
        self._prev_entries: dict[str, dict[str, _ContractDayEntry]] = {}

    def _ensure_day(self, trading_day: date) -> None:
        if self._day != trading_day:
            self._day = trading_day
            self._entries.clear()
            self._prev_day.clear()
            self._prev_entries.clear()

    def record_contract(
        self,
        *,
        symbol: str,
        contract_symbol: str,
        contract_type: Literal["CALL", "PUT"],
        trade_day: date,
        trading_day: date,
        volume: int,
        price: float,
        vwap: float | None = None,
        prev_session_day: date | None = None,
    ) -> None:
        self._ensure_day(trading_day)
        if volume <= 0 or price <= 0.0:
            return

        if trade_day == trading_day:
            sym_map = self._entries.setdefault(symbol, {})
            existing = sym_map.get(contract_symbol)
            if existing is None:
                ref_px = vwap if (vwap is not None and vwap > 0.0) else price
                sym_map[contract_symbol] = _ContractDayEntry(
                    contract_type=contract_type,
                    last_volume=volume,
                    dollars=volume * ref_px * 100.0,
                    trades=1,
                )
            elif volume > existing.last_volume:
                delta = volume - existing.last_volume
                existing.dollars += delta * price * 100.0
                existing.last_volume = volume
                existing.trades += 1
        elif prev_session_day is not None and trade_day == prev_session_day:
            prev_d = self._prev_day.get(symbol)
            if prev_d != prev_session_day:
                self._prev_day[symbol] = prev_session_day
                self._prev_entries[symbol] = {}
            ref_px = vwap if (vwap is not None and vwap > 0.0) else price
            self._prev_entries[symbol][contract_symbol] = _ContractDayEntry(
                contract_type=contract_type,
                last_volume=volume,
                dollars=volume * ref_px * 100.0,
                trades=1,
            )

    def summary_for(self, symbol: str, trading_day: date) -> DailyOptionsSummary:
        self._ensure_day(trading_day)
        entries = self._entries.get(symbol, {}).values()
        put_trades = put_contracts = call_trades = call_contracts = 0
        put_dollars = call_dollars = 0.0
        for e in entries:
            if e.contract_type == "PUT":
                put_trades += e.trades
                put_contracts += e.last_volume
                put_dollars += e.dollars
            else:
                call_trades += e.trades
                call_contracts += e.last_volume
                call_dollars += e.dollars

        prev_d = self._prev_day.get(symbol)
        prev_entries = self._prev_entries.get(symbol, {}).values() if prev_d else ()
        prev_put_trades = prev_call_trades = 0
        prev_put_dollars = prev_call_dollars = 0.0
        for e in prev_entries:
            if e.contract_type == "PUT":
                prev_put_trades += e.trades
                prev_put_dollars += e.dollars
            else:
                prev_call_trades += e.trades
                prev_call_dollars += e.dollars

        return DailyOptionsSummary(
            trading_day=trading_day,
            estimated=True,
            put_trades=put_trades,
            put_contracts=put_contracts,
            put_dollars=round(put_dollars, 2),
            call_trades=call_trades,
            call_contracts=call_contracts,
            call_dollars=round(call_dollars, 2),
            prev_day=prev_d,
            prev_put_trades=prev_put_trades,
            prev_put_dollars=round(prev_put_dollars, 2),
            prev_call_trades=prev_call_trades,
            prev_call_dollars=round(prev_call_dollars, 2),
        )

    def purge_symbol(self, symbol: str) -> None:
        self._entries.pop(symbol, None)
        self._prev_day.pop(symbol, None)
        self._prev_entries.pop(symbol, None)


class TickerSnapshot(BaseModel):
    """Live quote & aggregated order-flow snapshot for one watched ticker."""

    symbol: str
    spot_symbol: str
    tape_symbol: str
    is_proxy: bool = False
    price: float = 0.0
    prev_close: float = 0.0
    change: float = 0.0
    change_pct: float = 0.0
    bid: float | None = None
    ask: float | None = None
    bid_size: int | None = None
    ask_size: int | None = None
    volume: int = 0
    vwap: float | None = None
    session: MarketSession = MarketSession.CLOSED
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    # Aggregated order-flow metrics
    share_bull_dollars: float = 0.0
    share_bear_dollars: float = 0.0
    share_bull_count: int = 0
    share_bear_count: int = 0
    option_bull_dollars: float = 0.0
    option_bear_dollars: float = 0.0
    option_call_dollars: float = 0.0
    option_put_dollars: float = 0.0
    option_bull_count: int = 0
    option_bear_count: int = 0
    top_bull_contract: str = ""
    top_bear_contract: str = ""
    daily_options: DailyOptionsSummary | None = None

    @property
    def shares_sentiment(self) -> Sentiment:
        return _score_flow(self.share_bull_dollars, self.share_bear_dollars)

    @property
    def options_sentiment(self) -> Sentiment:
        return _score_flow(self.option_bull_dollars, self.option_bear_dollars)

    @property
    def divergent(self) -> bool:
        shares, options = self.shares_sentiment, self.options_sentiment
        return (shares.is_bullish and options.is_bearish) or (
            shares.is_bearish and options.is_bullish
        )

    @property
    def net_flow_dollars(self) -> float:
        return (self.share_bull_dollars - self.share_bear_dollars) + (
            self.option_bull_dollars - self.option_bear_dollars
        )

    @property
    def overall_sentiment(self) -> Sentiment:
        # Weight options flow heavily alongside shares flow + spot change
        opt_tot = self.option_bull_dollars + self.option_bear_dollars
        sh_tot = self.share_bull_dollars + self.share_bear_dollars
        opt_score = (
            (self.option_bull_dollars - self.option_bear_dollars) / opt_tot if opt_tot > 0 else 0.0
        )
        sh_score = (
            (self.share_bull_dollars - self.share_bear_dollars) / sh_tot if sh_tot > 0 else 0.0
        )
        trend_score = max(-1.0, min(1.0, self.change_pct / 2.5))
        if opt_tot > 0 and sh_tot > 0:
            score = 0.45 * opt_score + 0.40 * sh_score + 0.15 * trend_score
        elif opt_tot > 0:
            score = 0.75 * opt_score + 0.25 * trend_score
        elif sh_tot > 0:
            score = 0.75 * sh_score + 0.25 * trend_score
        else:
            score = trend_score
        if score >= 0.42:
            return Sentiment.STRONG_BULL
        if score >= 0.12:
            return Sentiment.BULLISH
        if score <= -0.42:
            return Sentiment.STRONG_BEAR
        if score <= -0.12:
            return Sentiment.BEARISH
        return Sentiment.NEUTRAL


def _score_flow(bull: float, bear: float) -> Sentiment:
    total = bull + bear
    if total <= 0:
        return Sentiment.NEUTRAL
    ratio = (bull - bear) / total
    if ratio >= 0.45:
        return Sentiment.STRONG_BULL
    if ratio >= 0.12:
        return Sentiment.BULLISH
    if ratio <= -0.45:
        return Sentiment.STRONG_BEAR
    if ratio <= -0.12:
        return Sentiment.BEARISH
    return Sentiment.NEUTRAL


class ProviderHealth(BaseModel):
    provider: str
    ok: bool
    latency_ms: float
    message: str
    streaming: bool = False
    tickers_checked: int = 0


class OptionChainLeg(BaseModel):
    """Single Call or Put contract leg inside a live options chain strike row."""

    model_config = ConfigDict(frozen=True)

    contract_symbol: str
    contract_type: Literal["CALL", "PUT"]
    strike: float
    expiration: date
    last: float = 0.0
    bid: float | None = None
    ask: float | None = None
    change: float = 0.0
    change_pct: float = 0.0
    volume: int = 0
    open_interest: int = 0
    implied_volatility: float | None = None
    in_the_money: bool = False
    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    last_trade_ts: datetime | None = None
    bid_volume: int = 0
    ask_volume: int = 0
    mid_volume: int = 0

    @property
    def mid(self) -> float:
        if self.bid is not None and self.ask is not None and self.ask > 0:
            return (self.bid + self.ask) / 2.0
        return self.last

    @property
    def day_premium(self) -> float:
        px = self.last if self.last > 0 else self.mid
        return round(self.volume * px * 100.0, 2)

    @property
    def is_unusual(self) -> bool:
        return self.volume >= 500 and (
            self.open_interest == 0 or self.volume > self.open_interest * 1.25
        )


class OptionChainRow(BaseModel):
    """Paired Call + Put legs at a single strike price."""

    model_config = ConfigDict(frozen=True)

    strike: float
    call: OptionChainLeg | None = None
    put: OptionChainLeg | None = None


class OptionChainSnapshot(BaseModel):
    """Complete live options chain for one symbol and expiration with chain-wide analytics."""

    symbol: str
    source_symbol: str
    spot_price: float
    spot_change_pct: float = 0.0
    expiration: date
    dte: int = 0
    expirations: tuple[date, ...] = ()
    rows: tuple[OptionChainRow, ...] = ()
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    # Aggregated chain-wide intelligence for this expiration
    total_call_vol: int = 0
    total_put_vol: int = 0
    total_call_oi: int = 0
    total_put_oi: int = 0
    total_call_prem: float = 0.0
    total_put_prem: float = 0.0
    atm_strike: float | None = None
    atm_iv: float | None = None
    expected_move: float | None = None
    expected_move_pct: float | None = None
    max_pain: float | None = None
    call_wall_strike: float | None = None
    call_wall_oi: int = 0
    put_wall_strike: float | None = None
    put_wall_oi: int = 0

    @property
    def pc_vol_ratio(self) -> float | None:
        return (self.total_put_vol / self.total_call_vol) if self.total_call_vol > 0 else None

    @property
    def pc_oi_ratio(self) -> float | None:
        return (self.total_put_oi / self.total_call_oi) if self.total_call_oi > 0 else None
