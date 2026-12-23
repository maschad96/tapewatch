"""Read-only playback clock for captured tape. It has no path to ingest or alert code."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from tapewatch.models import OptionPrint, SharePrint

SPEEDS = (1, 5, 20)
Event = SharePrint | OptionPrint


@dataclass(frozen=True, slots=True)
class RecordingRef:
    """Timeline entry for an archived event whose payload stays on disk."""

    id: str
    timestamp: datetime
    option: bool


Entry = Event | RecordingRef


class Replay:
    def __init__(self, events: Iterable[Entry], speed: int = 1) -> None:
        self.events = sorted(events, key=lambda p: (p.timestamp, p.id))
        if not self.events:
            raise ValueError("No recorded events")
        if speed not in SPEEDS:
            raise ValueError("Invalid replay speed")
        self.speed = speed
        self.start = self.events[0].timestamp
        self._offsets = [(p.timestamp - self.start).total_seconds() for p in self.events]
        self.duration = self._offsets[-1]
        self.position = 0.0
        self.paused = False

    @property
    def timestamp(self) -> datetime:
        return self.start + timedelta(seconds=self.position)

    @property
    def finished(self) -> bool:
        return self.position >= self.duration

    @property
    def count(self) -> int:
        return bisect_right(self._offsets, self.position)

    def advance(self, elapsed: float) -> None:
        if not self.paused:
            self.seek(self.position + max(0, elapsed) * self.speed)

    def seek(self, seconds: float) -> None:
        self.position = min(self.duration, max(0, seconds))

    def step(self, direction: int) -> None:
        """Move by timestamp, keeping simultaneous observations together."""
        if direction > 0:
            self.seek(self._offsets[min(self.count, len(self.events) - 1)])
        else:
            index = bisect_right(self._offsets, self.position) - 1
            while index and self._offsets[index] == self.position:
                index -= 1
            self.seek(self._offsets[index])
