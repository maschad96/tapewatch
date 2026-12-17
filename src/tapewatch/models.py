"""Strict domain models for equities shares tape, options tape, and flow analytics."""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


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


class MarketSession(StrEnum):
    PRE = "PRE"
    REGULAR = "OPEN"
    POST = "POST"
    CLOSED = "CLOSED"


class SharePrint(BaseModel):
    """A single equities shares tape print with order-flow classification."""

    model_config = ConfigDict(frozen=True)

    id: str
    symbol: str = Field(..., min_length=1, max_length=12)
    source_symbol: str = Field(..., min_length=1, max_length=12)
    timestamp: datetime
    price: float = Field(..., gt=0.0)
    size: int = Field(..., ge=1)
    notional: float = Field(..., ge=0.0)
    bid: float | None = Field(default=None, ge=0.0)
    ask: float | None = Field(default=None, ge=0.0)
    side: TradeSide
    sentiment: Sentiment
    tags: tuple[str, ...] = ()
    reason: str = ""
    session: MarketSession = MarketSession.REGULAR
    is_live: bool = True

    @field_validator("timestamp")
    @classmethod
    def _ensure_utc(cls, v: datetime) -> datetime:
        return v.replace(tzinfo=UTC) if v.tzinfo is None else v.astimezone(UTC)

    @property
    def is_unusual(self) -> bool:
        return any(t in self.tags for t in ("WHALE", "BLOCK", "SWEEP"))


class OptionPrint(BaseModel):
    """A single options tape / order-flow print with bullish/bearish classification."""

    model_config = ConfigDict(frozen=True)

    id: str
    symbol: str = Field(..., min_length=1, max_length=12)
    source_symbol: str = Field(..., min_length=1, max_length=12)
    contract_symbol: str = Field(..., min_length=4, max_length=32)
    contract_type: Literal["CALL", "PUT"]
    strike: float = Field(..., gt=0.0)
    expiration: date
    dte: int = Field(..., ge=0)
    timestamp: datetime
    price: float = Field(..., gt=0.0)
    size: int = Field(..., ge=1)
    premium: float = Field(..., ge=0.0)
    bid: float | None = Field(default=None, ge=0.0)
    ask: float | None = Field(default=None, ge=0.0)
    volume: int = Field(..., ge=0)
    open_interest: int = Field(..., ge=0)
    implied_volatility: float | None = Field(default=None, ge=0.0)
    underlying_price: float | None = Field(default=None, gt=0.0)
    side: TradeSide
    sentiment: Sentiment
    tags: tuple[str, ...] = ()
    reason: str = ""
    is_live: bool = True

    @field_validator("timestamp")
    @classmethod
    def _ensure_utc(cls, v: datetime) -> datetime:
        return v.replace(tzinfo=UTC) if v.tzinfo is None else v.astimezone(UTC)

    @property
    def contract_label(self) -> str:
        exp_str = self.expiration.strftime("%m/%d")
        strike_str = f"{self.strike:.0f}" if self.strike.is_integer() else f"{self.strike:.1f}"
        cp = "C" if self.contract_type == "CALL" else "P"
        return f"{exp_str} {strike_str}{cp}"

    @property
    def is_unusual(self) -> bool:
        return any(t in self.tags for t in ("WHALE", "SWEEP", "UNUSUAL"))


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

    @property
    def shares_sentiment(self) -> Sentiment:
        return _score_flow(self.share_bull_dollars, self.share_bear_dollars)

    @property
    def options_sentiment(self) -> Sentiment:
        return _score_flow(self.option_bull_dollars, self.option_bear_dollars)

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
