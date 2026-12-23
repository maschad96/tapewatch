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
from tapewatch.preferences import Preferences
from tapewatch.scanner import repeat_count

WINDOW = timedelta(minutes=5)
MAX_AGE = timedelta(seconds=90)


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
    trigger: SharePrint | OptionPrint | None = None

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

    def __init__(self, preferences: Preferences | None = None) -> None:
        self.preferences = preferences or Preferences()
        self.history: deque[Alert] = deque(maxlen=250)
        self._recent: dict[str, dict[str, OptionPrint]] = defaultdict(dict)
        self._trend: dict[str, tuple[int, datetime, ActivityKind]] = {}
        self._cooldowns: dict[tuple[AlertKind, str, str], datetime] = {}
        self.unread = 0

    def configure(self, preferences: Preferences) -> None:
        """Do not mix signals evaluated under different rules in the same window."""
        tracked = set(self._recent) | {k[1] for k in self._cooldowns}
        for symbol in tracked:
            old = self.preferences.rule_for(symbol)
            if old != preferences.rule_for(symbol) or (
                old.scanner
                and self.preferences.scanners[old.scanner] != preferences.scanners.get(old.scanner)
            ):
                self.forget(symbol)
        self.preferences = preferences

    def forget(self, symbol: str) -> None:
        self._recent.pop(symbol, None)
        self._trend.pop(symbol, None)
        self._cooldowns = {k: t for k, t in self._cooldowns.items() if k[1] != symbol}

    def observe(self, events: Iterable[SharePrint | OptionPrint], now: datetime) -> list[Alert]:
        emitted: list[Alert] = []
        cutoff = now - WINDOW
        self._cooldowns = {k: t for k, t in self._cooldowns.items() if t > now}

        def record(alert: Alert) -> None:
            key = (
                alert.kind,
                alert.symbol,
                alert.contract.contract_symbol if alert.contract else "",
            )
            if key in self._cooldowns:
                return
            delay = self.preferences.rule_for(alert.symbol).cooldown
            if delay:
                self._cooldowns[key] = now + timedelta(seconds=delay)
            self.history.appendleft(alert)
            self.unread = min(len(self.history), self.unread + 1)
            emitted.append(alert)

        # A delayed print can complete a repeat even when a later trade was already seen.
        # Anchor replay to a newly accepted event from this batch.
        touched: dict[str, dict[str, OptionPrint]] = defaultdict(dict)
        for p in events:
            if (
                not p.is_observation
                or not now - MAX_AGE <= p.timestamp <= now
                or p.timestamp.astimezone(ET).date() != now.astimezone(ET).date()
            ):
                continue
            rule = self.preferences.rule_for(p.symbol)
            if rule.scanner is not None and (
                not isinstance(p, OptionPrint)
                or not self.preferences.scanners[rule.scanner].matches(p)
            ):
                continue
            if isinstance(p, OptionPrint):
                if p.id in self._recent[p.symbol]:
                    continue
                self._recent[p.symbol][p.id] = p
                current = touched[p.symbol].get(p.contract_symbol)
                if current is None or (current.timestamp, current.volume) < (p.timestamp, p.volume):
                    touched[p.symbol][p.contract_symbol] = p
                value, threshold = p.premium, rule.option_premium
            else:
                value, threshold = p.notional, rule.share_notional
            if p.activity == ActivityKind.EXECUTION and 0 < threshold <= value:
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
                        p,
                    )
                )

        for symbol, contracts in touched.items():
            rule = self.preferences.rule_for(symbol)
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

            for contract, group in grouped.items():
                count = repeat_count(group)
                if 0 < rule.repeat_count <= count:
                    last = contracts[contract]
                    record(
                        Alert(
                            AlertKind.REPEAT,
                            now,
                            symbol,
                            f"{last.contract_label} · {count} updates in 5m",
                            _origin(group),
                            last,
                            last,
                        )
                    )

            total = bull + bear
            if (
                not 0 < rule.reversal_premium <= total
                or bull == bear
                or abs(bull - bear) < total * rule.imbalance_pct / 100
            ):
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
                        trigger=max(contracts.values(), key=lambda p: p.timestamp),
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
