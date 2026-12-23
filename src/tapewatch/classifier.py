"""Institutional order-flow classification engine (Lee-Ready Shares + Options Quote Rule)."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime
from typing import Literal

from tapewatch.models import (
    ET,
    ActivityKind,
    MarketSession,
    OptionChainLeg,
    OptionChainRow,
    OptionChainSnapshot,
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
    activity: ActivityKind = ActivityKind.EXECUTION,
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

    if not is_live:
        activity = ActivityKind.BACKFILL
    if activity == ActivityKind.EXECUTION:
        if notional >= SHARE_WHALE_NOTIONAL:
            tags.append("WHALE")
        elif notional >= SHARE_BLOCK_NOTIONAL or size >= SHARE_BLOCK_SIZE:
            tags.append("BLOCK")
    elif notional >= 50_000_000.0:
        tags.append("HEAVY")

    if session in (MarketSession.PRE, MarketSession.POST) and "EXT" not in tags:
        tags.append("EXT")

    if activity != ActivityKind.EXECUTION and side not in (TradeSide.UPTICK, TradeSide.DOWNTICK):
        reason = f"Last price {price:.2f} · inferred side {side.value}"
    return SharePrint(
        activity=activity,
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
    activity: ActivityKind = ActivityKind.EXECUTION,
) -> OptionPrint:
    """Classify an options tape print using Quote Rule x Call/Put directional mapping.

    Directional rules:
    - CALL bought at/above ASK  -> BULLISH (STRONG_BULL if sweep/whale/unusual)
    - PUT  sold   at/below BID  -> BULLISH (short put floor / bullish positioning)
    - PUT  bought at/above ASK  -> BEARISH (STRONG_BEAR if sweep/whale/unusual)
    - CALL sold   at/below BID  -> BEARISH (call overwriting / bearish cap)
    - MID  (between bid & ask)  -> NEUTRAL
    """
    if not is_live:
        activity = ActivityKind.BACKFILL
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    ref_day = today or timestamp.astimezone(ET).date()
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
    if activity == ActivityKind.EXECUTION:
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
    strong = activity == ActivityKind.EXECUTION and (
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

    if activity != ActivityKind.EXECUTION:
        reason = f"Last quote comparison {quote_ctx} · inferred side {side.value}"
    return OptionPrint(
        activity=activity,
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


def classify_leg_quote_side(
    price: float, bid: float | None, ask: float | None
) -> Literal["ASK", "BID", "MID"]:
    """Classify an option leg's last price against its live NBBO using the exact tape quote rule."""
    if price <= 0:
        return "MID"
    if bid is not None and ask is not None and ask > 0 and ask >= bid:
        spread = ask - bid
        mid = (bid + ask) / 2.0
        eps = max(spread * 0.05, 0.005)
        if price >= ask - eps or (spread > 0 and price >= mid + spread * 0.15):
            return "ASK"
        if bid > 0 and (price <= bid + eps or (spread > 0 and price <= mid - spread * 0.15)):
            return "BID"
        return "MID"
    if ask is not None and ask > 0 and price >= ask:
        return "ASK"
    return "MID"


def format_trade_count(n: int) -> str:
    """Human-friendly trade count (600 -> '600', 2101 -> '2,101', 125400 -> '125.4K')."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 100_000:
        return f"{n / 1_000:.1f}K"
    return f"{n:,}"


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def black_scholes_greeks(
    *,
    spot: float,
    strike: float,
    dte: int,
    iv: float | None,
    contract_type: Literal["CALL", "PUT"],
    rate: float = 0.045,
) -> tuple[float | None, float | None, float | None]:
    """Compute (delta, gamma, daily_theta) via Black-Scholes when provider omits Greeks."""
    if spot <= 0 or strike <= 0 or iv is None or iv <= 0.001 or iv > 10.0:
        return None, None, None
    t = max(float(dte), 0.15) / 365.0
    sqrt_t = math.sqrt(t)
    denom = iv * sqrt_t
    if denom <= 1e-9:
        return None, None, None
    d1 = (math.log(spot / strike) + (rate + 0.5 * iv * iv) * t) / denom
    d2 = d1 - denom
    pdf_d1 = _norm_pdf(d1)
    gamma = pdf_d1 / (spot * denom)
    disc = math.exp(-rate * t)
    if contract_type == "CALL":
        delta = _norm_cdf(d1)
        theta_yr = -(spot * pdf_d1 * iv) / (2.0 * sqrt_t) - rate * strike * disc * _norm_cdf(d2)
    else:
        delta = _norm_cdf(d1) - 1.0
        theta_yr = -(spot * pdf_d1 * iv) / (2.0 * sqrt_t) + rate * strike * disc * _norm_cdf(-d2)
    return round(delta, 3), gamma, round(theta_yr / 365.0, 4)


def compute_max_pain(rows: list[OptionChainRow]) -> float | None:
    """Return the expiration strike minimizing total ITM Call + Put open-interest payout."""
    if not rows:
        return None
    strike_oi: list[tuple[float, int, int]] = [
        (
            r.strike,
            r.call.open_interest if r.call else 0,
            r.put.open_interest if r.put else 0,
        )
        for r in rows
    ]
    if all(coi == 0 and poi == 0 for _, coi, poi in strike_oi):
        return None
    best_strike: float | None = None
    best_pain = float("inf")
    for cand, _, _ in strike_oi:
        pain = 0.0
        for st, coi, poi in strike_oi:
            if coi > 0 and cand > st:
                pain += (cand - st) * coi
            if poi > 0 and st > cand:
                pain += (st - cand) * poi
        if pain < best_pain:
            best_pain = pain
            best_strike = cand
    return best_strike


def build_option_chain_snapshot(
    *,
    symbol: str,
    source_symbol: str,
    spot_price: float,
    spot_change_pct: float,
    expiration: date,
    expirations: list[date],
    calls: list[OptionChainLeg],
    puts: list[OptionChainLeg],
    today: date | None = None,
) -> OptionChainSnapshot:
    """Pair calls & puts by strike and compute Max Pain, Expected Move, ATM IV, and OI walls."""
    ref_day = today or datetime.now().date()
    dte = max(0, (expiration - ref_day).days)

    call_map = {c.strike: c for c in calls}
    put_map = {p.strike: p for p in puts}
    strikes = sorted(set(call_map) | set(put_map))
    rows = [OptionChainRow(strike=k, call=call_map.get(k), put=put_map.get(k)) for k in strikes]

    tot_cv = sum(c.volume for c in calls)
    tot_pv = sum(p.volume for p in puts)
    tot_coi = sum(c.open_interest for c in calls)
    tot_poi = sum(p.open_interest for p in puts)
    tot_cprem = round(sum(c.day_premium for c in calls), 2)
    tot_pprem = round(sum(p.day_premium for p in puts), 2)

    atm_row = (
        min(rows, key=lambda r: abs(r.strike - spot_price)) if (rows and spot_price > 0) else None
    )
    atm_strike = atm_row.strike if atm_row else None
    atm_iv: float | None = None
    exp_move: float | None = None
    exp_move_pct: float | None = None
    if atm_row is not None:
        ivs = [
            leg.implied_volatility
            for leg in (atm_row.call, atm_row.put)
            if leg is not None and leg.implied_volatility and 0.005 < leg.implied_volatility < 10.0
        ]
        if ivs:
            atm_iv = sum(ivs) / len(ivs)
        c_mid = atm_row.call.mid if atm_row.call else 0.0
        p_mid = atm_row.put.mid if atm_row.put else 0.0
        if c_mid > 0 and p_mid > 0:
            # Standard straddle expected move (~85% of ATM straddle or exact straddle)
            exp_move = round(c_mid + p_mid, 2)
            if spot_price > 0:
                exp_move_pct = round(exp_move / spot_price * 100.0, 2)

    # Call Wall (highest call OI at/above 95% spot) & Put Wall (highest put OI at/below 105% spot)
    call_wall_leg = max(
        [c for c in calls if spot_price <= 0 or c.strike >= spot_price * 0.95] or calls,
        key=lambda c: c.open_interest,
        default=None,
    )
    put_wall_leg = max(
        [p for p in puts if spot_price <= 0 or p.strike <= spot_price * 1.05] or puts,
        key=lambda p: p.open_interest,
        default=None,
    )

    return OptionChainSnapshot(
        symbol=symbol,
        source_symbol=source_symbol,
        spot_price=spot_price,
        spot_change_pct=spot_change_pct,
        expiration=expiration,
        dte=dte,
        expirations=tuple(sorted(set(expirations))),
        rows=tuple(rows),
        total_call_vol=tot_cv,
        total_put_vol=tot_pv,
        total_call_oi=tot_coi,
        total_put_oi=tot_poi,
        total_call_prem=tot_cprem,
        total_put_prem=tot_pprem,
        atm_strike=atm_strike,
        atm_iv=atm_iv,
        expected_move=exp_move,
        expected_move_pct=exp_move_pct,
        max_pain=compute_max_pain(rows),
        call_wall_strike=(
            call_wall_leg.strike if (call_wall_leg and call_wall_leg.open_interest > 0) else None
        ),
        call_wall_oi=call_wall_leg.open_interest if call_wall_leg else 0,
        put_wall_strike=(
            put_wall_leg.strike if (put_wall_leg and put_wall_leg.open_interest > 0) else None
        ),
        put_wall_oi=put_wall_leg.open_interest if put_wall_leg else 0,
    )
