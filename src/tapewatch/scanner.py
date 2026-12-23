"""Pure analytics for captured, incremental tape observations."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from math import isfinite

from tapewatch.classifier import format_dollars
from tapewatch.models import ET, ActivityKind, OptionPrint, SharePrint

WINDOWS = (1, 5, 15)
REPEAT_COUNT = 3


class Moneyness(StrEnum):
    ANY = "Any"
    ITM = "ITM"
    ATM = "ATM"
    OTM = "OTM"


@dataclass(frozen=True)
class OptionFilters:
    min_premium: float = 0
    min_dte: int = 0
    max_dte: int | None = None
    moneyness: Moneyness = Moneyness.ANY
    min_volume_oi: float = 0

    def __post_init__(self) -> None:
        for value in (self.min_premium, self.min_volume_oi, self.min_dte):
            if not isfinite(value) or value < 0:
                raise ValueError("Enter finite, nonnegative values")
        if self.max_dte is not None and self.max_dte < self.min_dte:
            raise ValueError("Maximum DTE must be at least minimum DTE")

    @property
    def label(self) -> str:
        parts = []
        if self.min_premium:
            parts.append(f"≥{format_dollars(self.min_premium)}")
        if self.min_dte or self.max_dte is not None:
            end = self.max_dte if self.max_dte is not None else "∞"
            parts.append(f"{self.min_dte}–{end}D")
        if self.moneyness != Moneyness.ANY:
            parts.append(self.moneyness.value)
        if self.min_volume_oi:
            parts.append(f"V/OI≥{self.min_volume_oi:g}")
        return " · ".join(parts)

    def matches(self, op: OptionPrint) -> bool:
        if op.premium < self.min_premium or op.dte < self.min_dte:
            return False
        if self.max_dte is not None and op.dte > self.max_dte:
            return False
        if self.min_volume_oi and (
            not op.open_interest or op.volume / op.open_interest < self.min_volume_oi
        ):
            return False
        return self.moneyness == Moneyness.ANY or self.moneyness in op.tags


@dataclass(frozen=True)
class Pace:
    premium: float
    contracts: int
    premium_change: float  # Change in dollars per minute versus the preceding window
    volume_change: float  # Change in contracts per minute


@dataclass(frozen=True)
class HotContract:
    latest: OptionPrint
    windows: dict[int, Pace]
    repeats: int
    estimated: bool


def repeat_count(events: Iterable[OptionPrint]) -> int:
    """Count distinct executions and increasing cumulative readings of one contract."""
    seen: set[str] = set()
    high = 0
    count = 0
    for event in sorted(events, key=lambda p: (p.timestamp, p.volume)):
        if not event.is_observation or event.id in seen:
            continue
        seen.add(event.id)
        if event.activity == ActivityKind.EXECUTION or event.volume > high:
            count += 1
        high = max(high, event.volume)
    return count


def hot_contracts(
    events: Iterable[OptionPrint], as_of: datetime, window: int = 5
) -> list[HotContract]:
    """Rank dollar flow and positive acceleration using equal-weight normalized scores."""
    groups: dict[tuple[str, str], list[OptionPrint]] = defaultdict(list)
    start = as_of - timedelta(minutes=2 * max(WINDOWS))
    day = as_of.astimezone(ET).date()
    for op in events:
        if (
            op.is_observation
            and start < op.timestamp <= as_of
            and op.timestamp.astimezone(ET).date() == day
        ):
            groups[op.symbol, op.contract_symbol].append(op)

    ranked: list[HotContract] = []
    for group in groups.values():
        latest = max(group, key=lambda p: p.timestamp)
        if latest.timestamp <= as_of - timedelta(minutes=window):
            continue
        stats: dict[int, Pace] = {}
        for minutes in WINDOWS:
            span = timedelta(minutes=minutes)
            current = [p for p in group if p.timestamp > as_of - span]
            prior = [p for p in group if as_of - 2 * span < p.timestamp <= as_of - span]
            dollars = sum(p.premium for p in current)
            volume = sum(p.size for p in current)
            stats[minutes] = Pace(
                dollars,
                volume,
                (dollars - sum(p.premium for p in prior)) / minutes,
                (volume - sum(p.size for p in prior)) / minutes,
            )
        repeats = repeat_count(p for p in group if p.timestamp > as_of - timedelta(minutes=5))
        ranked.append(
            HotContract(
                latest, stats, repeats, any(p.activity == ActivityKind.ESTIMATE for p in group)
            )
        )

    if not ranked:
        return []
    metrics = [r.windows[window] for r in ranked]
    max_dollars = max(p.premium for p in metrics) or 1
    max_delta = max(0.0, max(p.premium_change for p in metrics)) or 1
    max_volume = max(0.0, max(p.volume_change for p in metrics)) or 1

    def score(row: HotContract) -> tuple[float, float, str, str]:
        m = row.windows[window]
        total = (
            m.premium / max_dollars
            + max(0, m.premium_change) / max_delta
            + max(0, m.volume_change) / max_volume
        )
        return (-total, -m.premium, row.latest.symbol, row.latest.contract_symbol)

    return sorted(ranked, key=score)


def strike_totals(events: Iterable[OptionPrint]) -> dict[tuple[float, date], float]:
    """Captured call + put premium, grouped by strike and expiration for one underlying."""
    totals: dict[tuple[float, date], float] = defaultdict(float)
    for op in events:
        totals[op.strike, op.expiration] += op.premium
    return dict(totals)


@dataclass(frozen=True)
class FlowPoint:
    price: float | None
    vwap: float | None
    bullish: float
    bearish: float


@dataclass(frozen=True)
class FlowSeries:
    start: datetime
    end: datetime
    points: list[FlowPoint]


def flow_series(
    shares: Sequence[SharePrint], options: Sequence[OptionPrint], width: int
) -> FlowSeries | None:
    """Align four series on one timeline, carrying the last observed level across gaps."""
    events: list[SharePrint | OptionPrint] = [*shares, *options]
    events.sort(key=lambda p: p.timestamp)
    if not events or width <= 0:
        return None
    start, end = events[0].timestamp, events[-1].timestamp
    points: list[FlowPoint] = []
    total = bullish = bearish = 0.0
    size = index = 0
    price = None
    if start == end:
        width = 1
    for col in range(width):
        cutoff = end if col == width - 1 else start + (end - start) * col / (width - 1)
        while index < len(events) and events[index].timestamp <= cutoff:
            event = events[index]
            if isinstance(event, SharePrint):
                price = event.price
                total += price * event.size
                size += event.size
            elif event.sentiment.is_bullish:
                bullish += event.premium
            elif event.sentiment.is_bearish:
                bearish += event.premium
            index += 1
        points.append(FlowPoint(price, total / size if size else None, bullish, bearish))
    return FlowSeries(start, end, points)
