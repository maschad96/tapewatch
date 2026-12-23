"""Health of polling, separately from the arrival rate of trades."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum

from tapewatch.models import OptionPrint


class State(StrEnum):
    WAIT = "WAIT"
    OK = "OK"
    PARTIAL = "PARTIAL"
    MISSED = "MISSED"
    STALE = "STALE"


@dataclass(frozen=True)
class PollReport:
    source: str
    ok: bool
    requested: tuple[date, ...] = ()
    received: tuple[date, ...] = ()
    limited: bool = False
    completed_at: datetime | None = None

    @property
    def missing(self) -> tuple[date, ...]:
        return tuple(d for d in self.requested if d not in self.received)

    @property
    def partial(self) -> bool:
        return self.ok and (self.limited or bool(self.missing))


class OptionBatch(list[OptionPrint]):
    """Attach transport results to a particular batch, even when it has zero prints."""

    def __init__(self, prints: list[OptionPrint], reports: dict[str, PollReport]) -> None:
        super().__init__(prints)
        self.reports = reports


def stale_after(interval: float) -> float:
    return max(15.0, interval * 3)


class Continuity:
    """Only consecutive, timely observations can identify an incremental change."""

    def __init__(self) -> None:
        self._observed: dict[str, tuple[datetime, set[str]]] = {}

    def interrupt(self, symbol: str) -> None:
        self._observed.pop(symbol, None)

    def start(self, symbol: str, now: datetime, interval: float) -> set[str]:
        previous = self._observed.pop(symbol, None)
        if previous and 0 <= (now - previous[0]).total_seconds() <= stale_after(interval):
            return previous[1]
        return set()

    def finish(self, symbol: str, now: datetime, contracts: set[str]) -> None:
        self._observed[symbol] = now, contracts


@dataclass
class Channel:
    last_success: datetime | None = None
    latest: PollReport | None = None
    misses: int = 0

    def record(self, report: PollReport, now: datetime) -> None:
        if report.ok:
            self.last_success = report.completed_at or now
        if not report.ok or report.partial:
            self.misses += 1
        self.latest = report

    def age(self, now: datetime) -> float | None:
        if self.last_success is None:
            return None
        return max(0, (now - self.last_success).total_seconds())

    def state(self, now: datetime, interval: float) -> State:
        age = self.age(now)
        if age is not None and age > stale_after(interval):
            return State.STALE
        if self.latest is None:
            return State.WAIT
        if not self.latest.ok:
            return State.MISSED
        return State.PARTIAL if self.latest.partial else State.OK


@dataclass
class SymbolHealth:
    quotes: Channel = field(default_factory=Channel)
    options: Channel = field(default_factory=Channel)


def age_label(age: float | None) -> str:
    if age is None:
        return "—"
    if age < 60:
        return f"{int(age)}s"
    if age < 3600:
        return f"{int(age // 60)}m"
    return f"{int(age // 3600)}h"


@dataclass(frozen=True)
class FeedSummary:
    quotes: State
    options: State
    quote_age: float | None
    option_age: float | None
    coverage: str
    misses: int


class FeedMonitor:
    def __init__(self, quote_interval: float, option_interval: float) -> None:
        self.quote_interval = quote_interval
        self.option_interval = option_interval
        self.symbols: dict[str, SymbolHealth] = {}

    def for_symbol(self, symbol: str) -> SymbolHealth:
        return self.symbols.setdefault(symbol, SymbolHealth())

    def record_quotes(
        self, symbols: list[str], received: set[str], now: datetime, source: str
    ) -> None:
        for sym in symbols:
            self.for_symbol(sym).quotes.record(PollReport(source, sym in received), now)

    def record_options(
        self, symbols: list[str], prints: list[OptionPrint] | None, now: datetime, source: str
    ) -> None:
        for sym in symbols:
            if isinstance(prints, OptionBatch):
                report = prints.reports.get(sym, PollReport(source, False))
            else:
                # Third-party providers without per-expiry metadata report call success only.
                report = PollReport(source, prints is not None)
            self.for_symbol(sym).options.record(report, now)

    def summary(self, symbols: list[str], now: datetime) -> FeedSummary:
        rows = [self.for_symbol(s) for s in symbols]
        quotes = [s.quotes for s in rows]
        options = [s.options for s in rows]

        def worst(channels: list[Channel], interval: float) -> tuple[State, float | None]:
            states = {c.state(now, interval) for c in channels}
            ages = [age for c in channels if (age := c.age(now)) is not None]
            age = max(ages, default=None)
            for state in (State.STALE, State.MISSED, State.PARTIAL, State.WAIT, State.OK):
                if state in states:
                    return state, age
            return State.WAIT, None

        qs, qa = worst(quotes, self.quote_interval)
        os, oa = worst(options, self.option_interval)
        received = requested = 0
        unknown = False
        for channel in options:
            report = channel.latest
            if report and report.requested:
                received += len(report.received)
                requested += len(report.requested)
            else:
                unknown = True
        coverage = f"{received}/{requested}" if requested else "—"
        if requested and unknown:
            coverage += " + ?"
        return FeedSummary(qs, os, qa, oa, coverage, sum(c.misses for c in quotes + options))
