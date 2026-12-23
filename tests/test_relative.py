"""Time-aligned RVOL, complete windows and sparse local sessions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_terminal_design import _app, _option, _share

from tapewatch.charts import FlowScreen
from tapewatch.models import ET, ActivityKind, OptionPrint, SharePrint, resolve_trading_day
from tapewatch.relative import SPAN, Volume, baseline, captured_volume, compare, window_start
from tapewatch.storage import TapeStorage

START = datetime(2026, 3, 9, 9, 30, tzinfo=ET)  # Monday after the US DST change.


def sample(at: datetime, size: int) -> tuple[list[SharePrint], list[OptionPrint]]:
    shares, options = [], []
    for minute in range(5):
        ts = (at + timedelta(minutes=minute)).astimezone(UTC)
        update = {"timestamp": ts, "size": size, "id": ts.isoformat()}
        shares.append(_share(minute).model_copy(update=update))
        options.append(_option(minute, size).model_copy(update=update))
    return shares, options


def test_slot_boundaries_and_backfill_overlap() -> None:
    day = START.date()
    assert window_start(day, START + timedelta(minutes=4, seconds=59)) is None
    assert window_start(day, START + SPAN) == START
    assert window_start(day, START + timedelta(minutes=11)) == START + SPAN
    assert window_start(day, START + timedelta(days=1)) == START.replace(hour=15, minute=55)
    assert window_start(day, START - timedelta(days=1)) is None
    sh, op = sample(START, 20)
    bar = sh[0].model_copy(
        update={
            "id": "bar",
            "activity": ActivityKind.BACKFILL,
            "is_live": False,
            "tags": ("1M",),
            "size": 120,
        }
    )
    overlap = bar.model_copy(update={"id": "partial", "size": 100})
    delayed = op[0].model_copy(
        update={"activity": ActivityKind.BACKFILL, "is_live": False, "size": 30000}
    )
    later = op[0].model_copy(update={"timestamp": START + SPAN})
    volume = captured_volume(START, [*sh, bar, overlap], [*op, delayed, later])
    assert volume == Volume(200, 100)
    assert captured_volume(START, sh[1:], [*op[1:], delayed]) == Volume(None, None)
    assert compare(100, [40, None, 0, 60]).ratio == 2.0
    assert compare(None, [10]).ratio is None and compare(10, [None]).ratio is None


def test_historical_matches_are_per_symbol_et_slot_and_complete_day(tmp_path: Path) -> None:
    storage = TapeStorage(tmp_path / "tape.db")
    try:
        friday = START - timedelta(days=3)
        assert friday.utcoffset() != START.utcoffset()
        for d in [0, 1, 3, 4, 5, 8]:
            sh, op = sample(START - timedelta(days=d), 10 * d + 1)
            storage.save_shares(sh)
            storage.save_options(op[1:] if d == 4 else op)
        other, nearby = sample(friday + SPAN, 4000)
        storage.save_shares(other)
        storage.save_options(nearby)
        storage.save_shares(
            [
                p.model_copy(update={"id": "x" + p.id, "symbol": "NVDA"})
                for p in sample(friday, 3000)[0]
            ]
        )
        past = baseline(storage, "SPY", START)
        assert past == [Volume(155, 155), Volume(205, None), Volume(255, 255)]
        assert compare(410, [v.shares for v in past]).sessions == 3
        assert compare(410, [v.contracts for v in past]).ratio == 2
    finally:
        storage.close()


async def test_flow_rvol_uses_captured_activity_and_reports_missing_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = datetime.combine(resolve_trading_day(), START.time(), ET)

    class Clock:
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return (start + SPAN).astimezone(tz)

    monkeypatch.setattr("tapewatch.charts.datetime", Clock)
    app = _app(tmp_path)
    async with app.run_test(size=(115, 24)) as pilot:
        shares, options = sample(start, 100)
        app._ingest_shares(shares, persist=False)
        app._ingest_options(options, persist=False)
        await pilot.press("v")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, FlowScreen)
        assert "No comparable history" in str(screen.summary.content)
        await pilot.press("escape")
        previous = start - timedelta(days=1)
        while previous.weekday() >= 5:
            previous -= timedelta(days=1)
        sh, op = sample(previous, 50)
        app.storage.save_shares(sh)
        app.storage.save_options(op)
        await pilot.press("v")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, FlowScreen)
        assert str(screen.summary.content).count("2.00×") == 2
        assert "1 day" in str(screen.summary.content)
