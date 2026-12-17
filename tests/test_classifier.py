"""Unit tests for shares & options bullish/bearish order-flow classification."""

from __future__ import annotations

from datetime import UTC, date, datetime

from tapewatch.classifier import (
    classify_option_print,
    classify_share_print,
    format_count,
    format_dollars,
)
from tapewatch.models import MarketSession, Sentiment, TickerSnapshot, TradeSide

NOW = datetime(2026, 12, 16, 15, 30, 0, tzinfo=UTC)


def test_share_above_ask_is_strong_bull_sweep() -> None:
    pr = classify_share_print(
        print_id="s1",
        symbol="NVDA",
        source_symbol="NVDA",
        timestamp=NOW,
        price=124.10,
        size=10_000,
        bid=123.90,
        ask=124.00,
    )
    assert pr.side == TradeSide.ABOVE_ASK
    assert pr.sentiment == Sentiment.STRONG_BULL
    assert "SWEEP" in pr.tags
    assert "WHALE" in pr.tags
    assert pr.is_unusual


def test_share_at_bid_block_is_strong_bear() -> None:
    pr = classify_share_print(
        print_id="s2",
        symbol="TSLA",
        source_symbol="TSLA",
        timestamp=NOW,
        price=363.00,
        size=1_000,
        bid=363.00,
        ask=363.10,
    )
    assert pr.side == TradeSide.AT_BID
    assert pr.sentiment == Sentiment.STRONG_BEAR
    assert "BLOCK" in pr.tags


def test_share_falls_back_to_tick_rule_when_nbbo_absent() -> None:
    up = classify_share_print(
        print_id="s3",
        symbol="SPY",
        source_symbol="SPY",
        timestamp=NOW,
        price=696.50,
        size=500,
        prev_price=696.20,
        session=MarketSession.POST,
    )
    assert up.side == TradeSide.UPTICK
    assert up.sentiment == Sentiment.BULLISH
    assert "EXT" in up.tags

    dn = classify_share_print(
        print_id="s4",
        symbol="SPY",
        source_symbol="SPY",
        timestamp=NOW,
        price=695.90,
        size=500,
        prev_price=696.20,
    )
    assert dn.side == TradeSide.DOWNTICK
    assert dn.sentiment == Sentiment.BEARISH


def test_option_directional_matrix() -> None:
    # Call bought at ask -> Bullish
    c_ask = classify_option_print(
        print_id="o1",
        symbol="NVDA",
        source_symbol="NVDA",
        contract_symbol="NVDA261218C00130000",
        contract_type="CALL",
        strike=130.0,
        expiration=date(2026, 12, 18),
        timestamp=NOW,
        price=2.50,
        size=1500,
        bid=2.40,
        ask=2.50,
        volume=1500,
        open_interest=400,
        underlying_price=123.28,
        today=date(2026, 12, 16),
    )
    assert c_ask.side == TradeSide.AT_ASK
    assert c_ask.sentiment == Sentiment.STRONG_BULL
    assert "WHALE" in c_ask.tags
    assert "UNUSUAL" in c_ask.tags
    assert "OTM" in c_ask.tags
    assert c_ask.contract_label == "12/18 130C"

    # Put sold at bid -> Bullish (short put floor)
    p_bid = classify_option_print(
        print_id="o2",
        symbol="SPY",
        source_symbol="SPY",
        contract_symbol="SPY261216P00695000",
        contract_type="PUT",
        strike=695.0,
        expiration=date(2026, 12, 16),
        timestamp=NOW,
        price=1.20,
        size=100,
        bid=1.20,
        ask=1.28,
        volume=200,
        open_interest=500,
        underlying_price=696.15,
        today=date(2026, 12, 16),
    )
    assert p_bid.side == TradeSide.AT_BID
    assert p_bid.sentiment == Sentiment.BULLISH
    assert "0DTE" in p_bid.tags

    # Put bought above ask -> Strong Bearish Sweep
    p_aa = classify_option_print(
        print_id="o3",
        symbol="TSLA",
        source_symbol="TSLA",
        contract_symbol="TSLA261218P00350000",
        contract_type="PUT",
        strike=350.0,
        expiration=date(2026, 12, 18),
        timestamp=NOW,
        price=5.40,
        size=200,
        bid=5.00,
        ask=5.20,
        volume=600,
        open_interest=100,
        underlying_price=363.56,
        today=date(2026, 12, 16),
    )
    assert p_aa.side == TradeSide.ABOVE_ASK
    assert p_aa.sentiment == Sentiment.STRONG_BEAR
    assert "SWEEP" in p_aa.tags
    assert "UNUSUAL" in p_aa.tags

    # Call sold at bid -> Bearish
    c_bid = classify_option_print(
        print_id="o4",
        symbol="META",
        source_symbol="META",
        contract_symbol="META261218C00680000",
        contract_type="CALL",
        strike=680.0,
        expiration=date(2026, 12, 18),
        timestamp=NOW,
        price=8.00,
        size=20,
        bid=8.00,
        ask=8.40,
        volume=50,
        open_interest=500,
        underlying_price=677.91,
        today=date(2026, 12, 16),
    )
    assert c_bid.side == TradeSide.AT_BID
    assert c_bid.sentiment == Sentiment.BEARISH

    # Crossed at mid -> Neutral
    mid = classify_option_print(
        print_id="o5",
        symbol="MSFT",
        source_symbol="MSFT",
        contract_symbol="MSFT261218C00425000",
        contract_type="CALL",
        strike=425.0,
        expiration=date(2026, 12, 18),
        timestamp=NOW,
        price=3.00,
        size=10,
        bid=2.80,
        ask=3.20,
        volume=20,
        open_interest=200,
        today=date(2026, 12, 16),
    )
    assert mid.side == TradeSide.MID
    assert mid.sentiment == Sentiment.NEUTRAL


def test_snapshot_overall_sentiment_rollup() -> None:
    snap = TickerSnapshot(
        symbol="NVDA",
        spot_symbol="NVDA",
        tape_symbol="NVDA",
        price=123.28,
        change_pct=3.4,
        share_bull_dollars=2_000_000,
        share_bear_dollars=500_000,
        option_bull_dollars=1_500_000,
        option_bear_dollars=200_000,
    )
    assert snap.shares_sentiment == Sentiment.STRONG_BULL
    assert snap.options_sentiment == Sentiment.STRONG_BULL
    assert snap.overall_sentiment == Sentiment.STRONG_BULL
    assert format_dollars(1_550_000) == "$1.6M"
    assert format_dollars(-45_200) == "-$45.2K"
    assert format_count(33_264) == "33.3K"
