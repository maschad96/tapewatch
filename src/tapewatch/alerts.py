"""Session-local smart alerts. Only newly ingested observations enter the rolling window."""

from __future__ import annotations

import asyncio
import shutil
import sys
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from tapewatch.classifier import format_dollars
from tapewatch.config import ticker_label
from tapewatch.models import ET, ActivityKind, OptionPrint, SharePrint
from tapewatch.scanner import REPEAT_COUNT, repeat_count

WINDOW = timedelta(minutes=5)
MAX_AGE = timedelta(seconds=90)
MIN_REVERSAL_PREMIUM = 50_000


class AlertKind(StrEnum):
    WHALE = "Whale"
    REPEAT = "Repeat"
    REVERSAL = "Reversal"


@dataclass(frozen=True)
class Alert:
    kind: AlertKind
    timestamp: datetime
    symbol: str
    detail: str
    activity: ActivityKind
    contract: OptionPrint | None = None

    @property
    def message(self) -> str:
        return f"{ticker_label(self.symbol)} · {self.kind} · {self.activity} · {self.detail}"


def notification_text(hits: list[Alert]) -> str:
    """Keep one example of each signal when several arrive during a burst."""
    first: dict[AlertKind, Alert] = {}
    for hit in hits:
        first.setdefault(hit.kind, hit)
    lines = [first[k].message for k in AlertKind if k in first]
    if len(hits) > len(lines):
        lines.append(f"+{len(hits) - len(lines)} more in Smart Alerts")
    return "\n".join(lines)


def _origin(prints: Iterable[OptionPrint]) -> ActivityKind:
    if any(p.activity == ActivityKind.ESTIMATE for p in prints):
        return ActivityKind.ESTIMATE
    return ActivityKind.EXECUTION


class AlertBook:
    """Evaluate each polling batch together to avoid false mid-batch flips."""

    def __init__(self) -> None:
        self.history: deque[Alert] = deque(maxlen=250)
        self._recent: dict[str, dict[str, OptionPrint]] = defaultdict(dict)
        self._trend: dict[str, tuple[int, datetime, ActivityKind]] = {}
        self._cooldowns: dict[tuple[AlertKind, str, str], datetime] = {}
        self.unread = 0

    def forget(self, symbol: str) -> None:
        self._recent.pop(symbol, None)
        self._trend.pop(symbol, None)
        self._cooldowns = {k: t for k, t in self._cooldowns.items() if k[1] != symbol}

    def observe(self, events: Iterable[SharePrint | OptionPrint], now: datetime) -> list[Alert]:
        emitted: list[Alert] = []
        cutoff = now - WINDOW
        self._cooldowns = {k: t for k, t in self._cooldowns.items() if t > cutoff}

        def record(alert: Alert) -> None:
            key = (
                alert.kind,
                alert.symbol,
                alert.contract.contract_symbol if alert.contract else "",
            )
            if key in self._cooldowns:
                return
            self._cooldowns[key] = now
            self.history.appendleft(alert)
            self.unread = min(len(self.history), self.unread + 1)
            emitted.append(alert)

        touched: dict[str, set[str]] = defaultdict(set)
        for p in events:
            if (
                not p.is_observation
                or not now - MAX_AGE <= p.timestamp <= now
                or p.timestamp.astimezone(ET).date() != now.astimezone(ET).date()
            ):
                continue
            if isinstance(p, OptionPrint):
                if p.id in self._recent[p.symbol]:
                    continue
                self._recent[p.symbol][p.id] = p
                touched[p.symbol].add(p.contract_symbol)
            if p.is_whale:
                detail = (
                    f"{p.contract_label} · {format_dollars(p.premium)}"
                    if isinstance(p, OptionPrint)
                    else f"{p.size:,} shares · {format_dollars(p.notional)}"
                )
                record(
                    Alert(
                        AlertKind.WHALE,
                        now,
                        p.symbol,
                        detail,
                        p.activity,
                        p if isinstance(p, OptionPrint) else None,
                    )
                )

        for symbol, contracts in touched.items():
            recent = {k: p for k, p in self._recent[symbol].items() if p.timestamp > cutoff}
            self._recent[symbol] = recent
            grouped: dict[str, list[OptionPrint]] = defaultdict(list)
            bull = bear = 0.0
            for op in recent.values():
                if op.contract_symbol in contracts:
                    grouped[op.contract_symbol].append(op)
                if op.sentiment.is_bullish:
                    bull += op.premium
                elif op.sentiment.is_bearish:
                    bear += op.premium

            for group in grouped.values():
                count = repeat_count(group)
                if count >= REPEAT_COUNT:
                    last = max(group, key=lambda p: p.timestamp)
                    record(
                        Alert(
                            AlertKind.REPEAT,
                            now,
                            symbol,
                            f"{last.contract_label} · {count} updates in 5m",
                            _origin(group),
                            last,
                        )
                    )

            total = bull + bear
            if total < MIN_REVERSAL_PREMIUM or abs(bull - bear) < total * 0.20:
                continue
            direction = 1 if bull > bear else -1
            origin = _origin(recent.values())
            old = self._trend.get(symbol)
            self._trend[symbol] = direction, now, origin
            if old and old[0] != direction and old[1] > cutoff:
                label = "Bear → Bull" if direction == 1 else "Bull → Bear"
                record(
                    Alert(
                        AlertKind.REVERSAL,
                        now,
                        symbol,
                        f"{label} · 5m net {format_dollars(bull - bear)}",
                        ActivityKind.ESTIMATE if old[2] == ActivityKind.ESTIMATE else origin,
                    )
                )
        return emitted


def desktop_command(message: str) -> list[str] | None:
    """Pass all market text as arguments, never as a script or shell command."""
    if sys.platform == "darwin":
        script = (
            'on run argv\ndisplay notification (item 1 of argv) with title "TapeWatch"\nend run'
        )
        return ["/usr/bin/osascript", "-e", script, message]
    binary = shutil.which("notify-send")
    if binary:
        return [binary, "--app-name=TapeWatch", "--", "TapeWatch", message]
    return None


async def send_desktop(message: str) -> bool:
    command = desktop_command(message)
    if not command:
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            return await asyncio.wait_for(proc.wait(), timeout=4) == 0
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    except (OSError, TimeoutError):
        return False
