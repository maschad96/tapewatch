"""Read-only session replay with a market-time playhead and bounded visible rows."""

from __future__ import annotations

import asyncio
import time
from datetime import date

from rich.text import Text
from textual.binding import Binding

from tapewatch.alerts import Alert
from tapewatch.classifier import format_dollars
from tapewatch.config import ticker_label
from tapewatch.models import ET, OptionPrint
from tapewatch.replay import Entry, RecordingRef, Replay
from tapewatch.scanner_views import ScannerScreen, number, origin
from tapewatch.themes import palette
from tapewatch.widgets import format_et_time, premium_bar, sentiment_style


class ReplayScreen(ScannerScreen):
    heading = "Session Replay"
    table_id = "replay-table"
    shortcuts = "Space  Pause/play   1/2/3  1×/5×/20×   ,/.  Day   ←/→  Event   Home/End  Seek"
    BINDINGS = [
        ("space", "pause", "Pause"),
        ("p", "pause", "Pause"),
        ("1", "speed(1)", "1×"),
        ("2", "speed(5)", "5×"),
        ("3", "speed(20)", "20×"),
        ("a", "anchor", "Jump to alert"),
        ("r", "lead_in", "Play lead-in"),
        ("comma", "day(1)", "Earlier"),
        ("full_stop", "day(-1)", "Later"),
        Binding("left", "step(-1)", "Previous event", priority=True),
        Binding("right", "step(1)", "Next event", priority=True),
        Binding("home", "seek(False)", "Start", priority=True),
        Binding("end", "seek(True)", "End", priority=True),
    ]

    def __init__(self, alert: Alert | None = None) -> None:
        super().__init__()
        self.alert = alert
        self.trigger = (alert.trigger or alert.contract) if alert else None
        self.anchor_index: int | None = None
        if alert:
            self.heading = "Alert Replay"
            self.shortcuts = (
                "a  Alert   r  Play from −60s   Space  Pause/play   ←/→  Step   1/2/3  Speed"
            )
        self.days: list[date] = []
        self.day_index = 0
        self.playback: Replay | None = None
        self.speed = 1
        self._last_clock = 0.0
        self._drawn = -1

    def on_mount(self) -> None:
        self.grid.show_cursor = False
        self.title_line()
        self.columns(
            "Time ET", "Kind", "Sym", "Instrument", ">Qty", ">Price", ">Value", "Flow", "Tags"
        )
        self.note.update("Read-only recording · Live capture continues separately")
        self.summary.update("Finding captured sessions…")
        self.run_worker(self._open(), exclusive=True)
        self.set_interval(0.2, self._tick)

    async def _open(self) -> None:
        if self.alert:
            stamp = self.trigger.timestamp if self.trigger else self.alert.timestamp
            self.days = [stamp.astimezone(ET).date()]
            await self._load_day()
            return
        symbols = self.desk.scanner_scope
        days = await asyncio.to_thread(self.desk.storage.recorded_days, symbols)
        shares, options = self.desk.recent_activity(symbols)
        recent = {p.timestamp.astimezone(ET).date() for p in [*shares, *options]}
        self.days = sorted(set(days) | recent, reverse=True)
        if not self.days:
            self.summary.update("No recorded activity for this scope yet.")
            return
        await self._load_day()

    async def _load_day(self) -> None:
        self.playback = None
        self._drawn = -1
        self.grid.clear()
        day = self.days[self.day_index]
        symbols = [self.alert.symbol] if self.alert else self.desk.scanner_scope
        scope = symbols[0] if len(symbols) == 1 else "WATCHLIST"
        if self.alert:
            self.title_line(f"{ticker_label(scope)}   ·   {day} ET   ·   {self.alert.kind}")
        else:
            self.title_line(
                f"{scope}   ·   {day} ET   ·   Day {self.day_index + 1}/{len(self.days)}"
            )
        self.summary.update("Loading session…")
        shares, options = self.desk.recent_activity(symbols)
        entries = await asyncio.to_thread(
            self.desk.storage.replay_index, symbols, day, [*shares, *options]
        )
        if not entries:
            if self.alert:
                self.footer.update(Text("Esc  Back to alerts", style=palette().accent))
            self.summary.update(
                "No recording remains for this alert."
                if self.alert
                else "No readable activity in this session."
            )
            return
        self.playback = await asyncio.to_thread(Replay, entries, self.speed)
        self.playback.speed = self.speed
        self._last_clock = time.monotonic()
        if self.alert:
            self.anchor_index = next(
                (i for i, e in enumerate(self.playback.events) if self._matches_trigger(e)), None
            )
            if self.anchor_index is None:
                self.note.update("Original event unavailable · Showing nearest recorded time")
            else:
                self.note.update(f"◆ {self.alert.message}   ·   Read only")
            self.action_anchor()
        else:
            self._draw()

    def _matches_trigger(self, entry: Entry) -> bool:
        option = entry.option if isinstance(entry, RecordingRef) else isinstance(entry, OptionPrint)
        return bool(
            self.trigger
            and option == isinstance(self.trigger, OptionPrint)
            and entry.id == self.trigger.id
        )

    def _seek_alert(self, lead: int) -> None:
        replay = self.playback
        if not self.alert or not replay:
            return
        stamp = self.trigger.timestamp if self.trigger else self.alert.timestamp
        if self.anchor_index is not None:
            stamp = replay.events[self.anchor_index].timestamp
        else:
            stamp = min(replay.events, key=lambda e: abs(e.timestamp - stamp)).timestamp
        replay.seek((stamp - replay.start).total_seconds() - lead)
        replay.paused = lead == 0
        self._last_clock = time.monotonic()
        self._drawn = -1
        self._draw()

    def action_anchor(self) -> None:
        self._seek_alert(0)

    def action_lead_in(self) -> None:
        self._seek_alert(60)

    def action_day(self, step: int) -> None:
        if len(self.days) > 1:
            self.day_index = (self.day_index + step) % len(self.days)
            self.run_worker(self._load_day(), exclusive=True)

    def action_step(self, step: int) -> None:
        if self.playback:
            self.playback.paused = True
            self.playback.step(step)
            self._draw()

    def action_seek(self, end: bool) -> None:
        if self.playback:
            self.playback.seek(self.playback.duration if end else 0)
            self._last_clock = time.monotonic()
            self._draw()

    def action_pause(self) -> None:
        if self.playback:
            self._tick()
            if self.playback.finished:
                if self.alert:
                    self.action_lead_in()
                    return
                self.playback.seek(0)
                self.playback.paused = False
            else:
                self.playback.paused = not self.playback.paused
            self._draw()

    def action_speed(self, speed: int) -> None:
        self.speed = speed
        if self.playback:
            self._tick()
            self.playback.speed = speed
            self._draw()

    def _tick(self) -> None:
        now = time.monotonic()
        replay = self.playback
        if replay and not replay.paused and not replay.finished:
            replay.advance(now - self._last_clock)
            self._draw()
        self._last_clock = now

    def _draw(self) -> None:
        replay = self.playback
        if replay is None:
            return
        p = palette()
        status = "PAUSED" if replay.paused else "COMPLETE" if replay.finished else "PLAY"
        line = Text(
            f"{status}   {replay.speed}×   {format_et_time(replay.timestamp)} ET    ",
            style=f"bold {p.accent}",
        )
        progress = replay.position / replay.duration if replay.duration else 1.0
        line.append(premium_bar(progress, 1, 16).ljust(16, "·"), style=p.put)
        count = replay.count
        line.append(f"   {count:,} / {len(replay.events):,} rows", style=p.text)
        if self.trigger:
            offset = (replay.timestamp - self.trigger.timestamp).total_seconds()
            line.append(f"   ◆ {offset:+.0f}s from alert", style=f"bold {p.hot}")
        self.summary.update(line)
        if count == self._drawn:
            return
        self._drawn = count
        self.run_worker(self._page(replay, count), group="page", exclusive=True)

    async def _page(self, replay: Replay, count: int) -> None:
        keys = replay.events[max(0, count - 150) : count]
        # A single poll can contain more than a page of simultaneous events.
        if self.anchor_index is not None and self.anchor_index < count - 150:
            entry = replay.events[self.anchor_index]
            if entry.timestamp == replay.timestamp:
                keys[0] = entry
        page = await asyncio.to_thread(self.desk.storage.replay_page, keys)
        if self.playback is not replay or self._drawn != count:
            return
        p = palette()
        self.grid.clear()
        self.grid.show_cursor = False
        highlight = None
        for row, event in enumerate(reversed(page)):
            trigger = self._matches_trigger(event)
            if trigger:
                highlight = row
            if isinstance(event, OptionPrint):
                label, value, color = event.contract_label, event.premium, p.put
            else:
                label, value, color = "SHARES", event.notional, p.accent
            self.grid.add_row(
                Text(
                    ("◆ " if trigger else "") + format_et_time(event.timestamp),
                    style=f"bold {p.hot}" if trigger else p.muted,
                ),
                origin(event.activity),
                Text(event.display_symbol, style=f"bold {p.ink}"),
                Text(label, style=color),
                number(f"{event.size:,}"),
                number(f"{event.price:,.2f}"),
                number(format_dollars(value)),
                Text(event.sentiment.short_label, style=sentiment_style(event.sentiment)),
                Text(" ".join(event.tags), style=p.hot if event.is_whale else p.muted),
            )
        if highlight is not None and replay.paused:
            self.grid.show_cursor = True
            self.center_row(highlight)
