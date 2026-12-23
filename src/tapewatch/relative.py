"""Compare captured volume with the same completed Eastern-time window on prior days."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from statistics import fmean

from tapewatch.models import ET, ActivityKind, MarketSession, OptionPrint, SharePrint
from tapewatch.storage import TapeStorage

MINUTES = 5
SPAN = timedelta(minutes=MINUTES)
LOOKBACK_DAYS = 7


def window_start(day: date, now: datetime) -> datetime | None:
    """Last closed five-minute slot, capped at the regular close for past sessions."""
    local = now.astimezone(ET)
    if day > local.date() or day.weekday() > 4:
        return None
    end = min(local, datetime.combine(day, time(16), ET))
    start = end.replace(minute=end.minute // MINUTES * MINUTES, second=0, microsecond=0) - SPAN
    return start if start.time() >= time(9, 30) else None


@dataclass(frozen=True)
class Volume:
    shares: int | None
    contracts: int | None


def captured_volume(
    start: datetime, shares: Sequence[SharePrint], options: Sequence[OptionPrint]
) -> Volume:
    """Avoid adding overlapping snapshots. Never count a missing minute as zero."""
    bars = [0] * MINUTES
    trades = [0] * MINUTES
    contracts = [0] * MINUTES
    end = start + SPAN
    for share in shares:
        if share.session != MarketSession.REGULAR or not start <= share.timestamp < end:
            continue
        minute = int((share.timestamp - start).total_seconds() // 60)
        if share.activity == ActivityKind.BACKFILL and "1M" in share.tags:
            # A minute can be reloaded more than once as the bar fills in.
            bars[minute] = max(bars[minute], share.size)
        elif share.is_observation:
            trades[minute] += share.size
    for op in options:
        if op.is_observation and start <= op.timestamp < end:
            minute = int((op.timestamp - start).total_seconds() // 60)
            contracts[minute] += op.size
    per_minute = [bar or trade for bar, trade in zip(bars, trades, strict=True)]
    return Volume(
        sum(per_minute) if all(per_minute) else None, sum(contracts) if all(contracts) else None
    )


def baseline(storage: TapeStorage, symbol: str, start: datetime) -> list[Volume]:
    """Use indexed time ranges. Subtract local days before converting to UTC for DST."""
    past: list[Volume] = []
    for offset in range(1, LOOKBACK_DAYS + 1):
        slot = start - timedelta(days=offset)
        if slot.weekday() >= 5:
            continue
        shares, options = storage.recording([symbol], interval=(slot, slot + SPAN))
        if shares or options:
            past.append(captured_volume(slot, shares, options))
    return past


@dataclass(frozen=True)
class RelativeVolume:
    current: int | None
    average: float | None
    sessions: int

    @property
    def ratio(self) -> float | None:
        if self.current is None or not self.average:
            return None
        return self.current / self.average


def compare(current: int | None, history: Sequence[int | None]) -> RelativeVolume:
    matches = [v for v in history if v is not None and v > 0]
    return RelativeVolume(current, fmean(matches) if matches else None, len(matches))
