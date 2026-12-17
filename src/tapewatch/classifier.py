"""Institutional order-flow classification engine (Lee-Ready Shares + Options Quote Rule)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from tapewatch.models import (
    MarketSession,
    OptionPrint,
    Sentiment,
    SharePrint,
    TradeSide,
)

# Thresholds for institutional significance tags
SHARE_WHALE_NOTIONAL = 1_000_000.0
SHARE_BLOCK_NOTIONAL = 250_000.0
SHARE_BLOCK_SIZE = 10_000

OPTION_WHALE_PREMIUM = 250_000.0
OPTION_SWEEP_PREMIUM = 50_000.0
OPTION_UNUSUAL_MIN_VOL = 500


def _valid_nbbo(bid: float | None, ask: float | None, price: float) -> bool:
    """Return True when bid/ask form a sane, non-crossed, non-stale quote around price."""
    if bid is None or ask is None or bid <= 0 or ask <= 0:
        return False
    if ask < bid:
        return False
    spread = ask - bid
    # Reject stale after-hours quotes where spread is absurd (> 20% of price for shares,
    # or price is wildly detached from the quote).
    return not (price > 0 and spread > max(price * 0.25, 5.0))


def classify_share_print(
    *,
    print_id: str,
    symbol: str,
    source_symbol: str,
    timestamp: datetime,
    price: float,
    size: int,
    bid: float | None = None,
    ask: float | None = None,
    prev_price: float | None = None,
    bar_open: float | None = None,
    session: MarketSession = MarketSession.REGULAR,
    is_live: bool = True,
    extra_tags: tuple[str, ...] = (),
) -> SharePrint:
    """Classify an equities tape print as BULLISH / BEARISH / NEUTRAL via Lee-Ready rules."""
    notional = round(price * size, 2)
    tags: list[str] = list(extra_tags)

    side: TradeSide
    sentiment: Sentiment
    reason: str

    if _valid_nbbo(bid, ask, price):
        assert bid is not None and ask is not None
        spread = ask - bid
        mid = (bid + ask) / 2.0
        eps = max(spread * 0.05, 1e-4)

        if price > ask + eps:
            side = TradeSide.ABOVE_ASK
            sentiment = Sentiment.STRONG_BULL
            reason = f"Lifted above ask ({price:.2f} > {ask:.2f})"
            if notional >= 75_000:
                tags.append("SWEEP")
        elif price >= ask - eps or (spread > 0 and price >= mid + spread * 0.20):
            side = TradeSide.AT_ASK
            sentiment = (
                Sentiment.STRONG_BULL if notional >= SHARE_BLOCK_NOTIONAL else Sentiment.BULLISH
            )
            reason = f"Aggressive buyer at ask ({price:.2f} vs {bid:.2f}x{ask:.2f})"
        elif price < bid - eps:
            side = TradeSide.BELOW_BID
            sentiment = Sentiment.STRONG_BEAR
            reason = f"Hit below bid ({price:.2f} < {bid:.2f})"
            if notional >= 75_000:
                tags.append("SWEEP")
        elif price <= bid + eps or (spread > 0 and price <= mid - spread * 0.20):
            side = TradeSide.AT_BID
            sentiment = (
                Sentiment.STRONG_BEAR if notional >= SHARE_BLOCK_NOTIONAL else Sentiment.BEARISH
            )
            reason = f"Aggressive seller at bid ({price:.2f} vs {bid:.2f}x{ask:.2f})"
        else:
            # Inside midpoint: fall back to Lee-Ready tick rule
            side, sentiment, reason = _tick_rule(price, prev_price, bar_open, notional, is_live)
    else:
        side, sentiment, reason = _tick_rule(price, prev_price, bar_open, notional, is_live)

    if is_live:
        if notional >= SHARE_WHALE_NOTIONAL:
            tags.append("WHALE")
        elif notional >= SHARE_BLOCK_NOTIONAL or size >= SHARE_BLOCK_SIZE:
            tags.append("BLOCK")
    elif notional >= 50_000_000.0:
        tags.append("HEAVY")

    if session in (MarketSession.PRE, MarketSession.POST) and "EXT" not in tags:
        tags.append("EXT")

    return SharePrint(
        id=print_id,
        symbol=symbol,
        source_symbol=source_symbol,
        timestamp=timestamp,
        price=price,
        size=size,
        notional=notional,
        bid=bid,
        ask=ask,
        side=side,
        sentiment=sentiment,
        tags=tuple(dict.fromkeys(tags)),
        reason=reason,
        session=session,
        is_live=is_live,
    )


def _tick_rule(
    price: float,
    prev_price: float | None,
    bar_open: float | None,
    notional: float,
    is_live: bool,
) -> tuple[TradeSide, Sentiment, str]:
    ref = bar_open if (bar_open is not None and bar_open > 0 and bar_open != price) else prev_price
    if ref is not None and ref > 0:
        diff = price - ref
        pct = abs(diff) / ref
        if diff > 1e-5:
            strong = (is_live and notional >= SHARE_WHALE_NOTIONAL) or (
                not is_live and pct >= 0.0015
            )
            sent = Sentiment.STRONG_BULL if strong else Sentiment.BULLISH
            return TradeSide.UPTICK, sent, f"Uptick ({ref:.2f} -> {price:.2f})"
        if diff < -1e-5:
            strong = (is_live and notional >= SHARE_WHALE_NOTIONAL) or (
                not is_live and pct >= 0.0015
            )
            sent = Sentiment.STRONG_BEAR if strong else Sentiment.BEARISH
            return TradeSide.DOWNTICK, sent, f"Downtick ({ref:.2f} -> {price:.2f})"
    return TradeSide.MID, Sentiment.NEUTRAL, f"Mid/flat print at {price:.2f}"


def classify_option_print(
    *,
    print_id: str,
    symbol: str,
    source_symbol: str,
    contract_symbol: str,
    contract_type: Literal["CALL", "PUT"],
    strike: float,
    expiration: date,
    timestamp: datetime,
    price: float,
    size: int,
    bid: float | None,
    ask: float | None,
    volume: int,
    open_interest: int,
    implied_volatility: float | None = None,
    underlying_price: float | None = None,
    today: date | None = None,
    is_live: bool = True,
) -> OptionPrint:
    """Classify an options tape print using Quote Rule x Call/Put directional mapping.

    Directional rules:
    - CALL bought at/above ASK  -> BULLISH (STRONG_BULL if sweep/whale/unusual)
    - PUT  sold   at/below BID  -> BULLISH (short put floor / bullish positioning)
    - PUT  bought at/above ASK  -> BEARISH (STRONG_BEAR if sweep/whale/unusual)
    - CALL sold   at/below BID  -> BEARISH (call overwriting / bearish cap)
    - MID  (between bid & ask)  -> NEUTRAL
    """
    ref_day = today or datetime.now().date()
    dte = max(0, (expiration - ref_day).days)
    premium = round(price * size * 100.0, 2)
    tags: list[str] = []

    # Determine aggressor side relative to option NBBO
    side: TradeSide = TradeSide.MID
    if bid is not None and ask is not None and ask > 0 and ask >= bid:
        spread = ask - bid
        mid = (bid + ask) / 2.0
        eps = max(spread * 0.05, 0.005)
        if price > ask + eps:
            side = TradeSide.ABOVE_ASK
        elif price >= ask - eps or (spread > 0 and price >= mid + spread * 0.15):
            side = TradeSide.AT_ASK
        elif bid > 0 and price < bid - eps:
            side = TradeSide.BELOW_BID
        elif bid > 0 and (price <= bid + eps or (spread > 0 and price <= mid - spread * 0.15)):
            side = TradeSide.AT_BID
        else:
            side = TradeSide.MID
    elif ask is not None and ask > 0 and price >= ask:
        side = TradeSide.AT_ASK

    # Unusual / whale / sweep / DTE / moneyness tags
    is_unusual_vol = volume >= OPTION_UNUSUAL_MIN_VOL and (
        open_interest == 0 or volume > open_interest * 1.25
    )
    if premium >= OPTION_WHALE_PREMIUM:
        tags.append("WHALE")
    if side in (TradeSide.ABOVE_ASK, TradeSide.BELOW_BID) and premium >= OPTION_SWEEP_PREMIUM:
        tags.append("SWEEP")
    if is_unusual_vol:
        tags.append("UNUSUAL")
    if dte == 0:
        tags.append("0DTE")

    if underlying_price and underlying_price > 0:
        pct_diff = abs(strike - underlying_price) / underlying_price
        if pct_diff <= 0.015:
            tags.append("ATM")
        elif (contract_type == "CALL" and strike > underlying_price) or (
            contract_type == "PUT" and strike < underlying_price
        ):
            tags.append("OTM")
        else:
            tags.append("ITM")

    # Map (contract_type, side) -> Sentiment & human-readable explanation
    strong = (
        premium >= OPTION_WHALE_PREMIUM
        or side in (TradeSide.ABOVE_ASK, TradeSide.BELOW_BID)
        or (is_unusual_vol and premium >= OPTION_SWEEP_PREMIUM)
    )
    quote_ctx = f"({price:.2f} vs {bid or 0:.2f}x{ask or 0:.2f})"

    if contract_type == "CALL":
        if side in (TradeSide.ABOVE_ASK, TradeSide.AT_ASK):
            sentiment = Sentiment.STRONG_BULL if strong else Sentiment.BULLISH
            reason = f"Calls bought at/above ask {quote_ctx}"
        elif side in (TradeSide.BELOW_BID, TradeSide.AT_BID):
            sentiment = Sentiment.STRONG_BEAR if strong else Sentiment.BEARISH
            reason = f"Calls sold at/below bid {quote_ctx}"
        else:
            sentiment = Sentiment.NEUTRAL
            reason = f"Calls crossed near mid {quote_ctx}"
    else:  # PUT
        if side in (TradeSide.ABOVE_ASK, TradeSide.AT_ASK):
            sentiment = Sentiment.STRONG_BEAR if strong else Sentiment.BEARISH
            reason = f"Puts bought at/above ask {quote_ctx}"
        elif side in (TradeSide.BELOW_BID, TradeSide.AT_BID):
            sentiment = Sentiment.STRONG_BULL if strong else Sentiment.BULLISH
            reason = f"Puts sold at/below bid {quote_ctx}"
        else:
            sentiment = Sentiment.NEUTRAL
            reason = f"Puts crossed near mid {quote_ctx}"

    return OptionPrint(
        id=print_id,
        symbol=symbol,
        source_symbol=source_symbol,
        contract_symbol=contract_symbol,
        contract_type=contract_type,
        strike=strike,
        expiration=expiration,
        dte=dte,
        timestamp=timestamp,
        price=price,
        size=size,
        premium=premium,
        bid=bid,
        ask=ask,
        volume=volume,
        open_interest=open_interest,
        implied_volatility=implied_volatility,
        underlying_price=underlying_price,
        side=side,
        sentiment=sentiment,
        tags=tuple(dict.fromkeys(tags)),
        reason=reason,
        is_live=is_live,
    )


def format_dollars(amount: float) -> str:
    """Compact human-readable dollar formatting ($12.4K, $3.1M, $1.2B)."""
    sign = "-" if amount < 0 else ""
    v = abs(amount)
    if v >= 1_000_000_000:
        return f"{sign}${v / 1_000_000_000:.1f}B"
    if v >= 1_000_000:
        return f"{sign}${v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"{sign}${v / 1_000:.1f}K"
    return f"{sign}${v:.0f}"


def format_count(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def format_trade_count(n: int) -> str:
    """Human-friendly trade count (600 -> '600', 2101 -> '2,101', 125400 -> '125.4K')."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 100_000:
        return f"{n / 1_000:.1f}K"
    return f"{n:,}"
