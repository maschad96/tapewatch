"""Deterministic probes of scanner math, source boundaries, and replay."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tapewatch.alerts import AlertBook, AlertKind, desktop_command, send_desktop
from tapewatch.classifier import classify_option_print, classify_share_print
from tapewatch.gamma import gamma_report
from tapewatch.models import (
    ET,
    ActivityKind,
    OptionChainLeg,
    OptionChainRow,
    OptionChainSnapshot,
    OptionPrint,
    Sentiment,
    TickerSnapshot,
)
from tapewatch.replay import RecordingRef, Replay
from tapewatch.scanner import (
    Moneyness,
    OptionFilters,
    flow_series,
    hot_contracts,
    repeat_count,
    strike_totals,
)
from tapewatch.storage import TapeStorage

NOW = datetime(2026, 12, 16, 15, tzinfo=UTC)
EXP = date(2026, 12, 18)


def option(
    ago: int,
    size: int = 100,
    *,
    contract: str = "TEST100C",
    volume: int = 1200,
    activity: ActivityKind = ActivityKind.EXECUTION,
    bear: bool = False,
) -> OptionPrint:
    return classify_option_print(
        print_id=f"{ago}-{contract}",
        symbol="SPY",
        source_symbol="SPY",
        contract_symbol=contract,
        contract_type="CALL",
        strike=100.25,
        expiration=EXP,
        timestamp=NOW - timedelta(seconds=ago),
        price=2,
        size=size,
        bid=2 if bear else 1.90,
        ask=2.1 if bear else 2,
        volume=volume,
        open_interest=400,
        underlying_price=100,
        activity=activity,
    )


def test_source_survives_storage_and_legacy_rows_are_conservative() -> None:
    whale = option(1, 2000)
    assert whale.is_whale
    for kind in (ActivityKind.BACKFILL, ActivityKind.ESTIMATE):
        aggregate = option(1, 2000, activity=kind)
        assert not aggregate.is_whale and "WHALE" not in aggregate.tags
        assert aggregate.is_live == (kind == ActivityKind.ESTIMATE)
        assert aggregate.activity == kind and "bought" not in aggregate.reason
        assert OptionPrint.model_validate_json(aggregate.model_dump_json()) == aggregate
    old = whale.model_dump(exclude={"activity"})
    old["tags"] = ["WHALE", "SWEEP", "UNUSUAL"]
    loaded = OptionPrint.model_validate(old)
    assert loaded.activity == ActivityKind.UNKNOWN and not loaded.is_observation
    assert loaded.tags == ("UNUSUAL",)
    assert not loaded.is_whale
    old["is_live"] = False
    assert OptionPrint.model_validate(old).activity == ActivityKind.BACKFILL
    assert whale.contract_label == "12/18 100.25C"


def test_adjacent_windows_use_size_only_and_exclude_stale_or_unknown_origins() -> None:
    events = [
        option(0, 100),
        option(59, 40, volume=1240, activity=ActivityKind.ESTIMATE),
        option(60, 30),
        option(120, 10),
        option(300, 5),
        option(900, 400),
        option(1800, 5000),
        option(-1, 9000),
        option(1, 9000, activity=ActivityKind.BACKFILL),
        option(3, 9000, activity=ActivityKind.UNKNOWN),
        option(2, 50, contract="OTHER100C"),
    ]
    top, second = hot_contracts(events, NOW, window=1)
    assert top.estimated and second.latest.contract_symbol == "OTHER100C"
    minute, five, fifteen = [top.windows[m] for m in (1, 5, 15)]
    assert minute.contracts == 140 and minute.premium == 28000
    assert minute.volume_change == 110 and minute.premium_change == 22000
    assert five.contracts == 180 and five.volume_change == 35
    assert fifteen.contracts == 185 and fifteen.volume_change == pytest.approx(-215 / 15)
    assert top.repeats == 4
    assert not hot_contracts([option(300)], NOW)
    assert not hot_contracts([option(1, activity=ActivityKind.BACKFILL)], NOW)


def test_rank_rewards_acceleration_and_separates_symbols() -> None:
    fast = option(1, 95, contract="FAST100C")
    slow = option(1, 100, contract="SLOW100C")
    prior = option(301, 200, contract="SLOW100C")
    other = slow.model_copy(update={"symbol": "SPX", "id": "spx"})
    ranked = hot_contracts([slow, fast, prior, other], NOW)
    assert len(ranked) == 3
    assert ranked[-1].latest == slow
    assert ranked[0].latest == other and ranked[1].latest == fast


def test_repeats_and_reversals_cooldown_and_batching() -> None:
    book = AlertBook()
    est = ActivityKind.ESTIMATE
    updates = [option(6 - i, volume=v, activity=est) for i, v in enumerate([10, 11, 11, 9, 12])]
    assert repeat_count(updates + updates) == 3
    assert not book.observe(updates[:4], NOW)
    hits = book.observe(updates[4:], NOW)
    assert [e.kind for e in hits] == [AlertKind.REPEAT]
    assert hits[0].activity == est
    assert not book.observe(updates, NOW)
    assert not book.observe([option(1, volume=13, activity=est)], NOW)
    reversal = option(0, size=1500, volume=1513, activity=est, bear=True)
    new = book.observe([reversal], NOW)
    assert [a.kind for a in new] == [AlertKind.REVERSAL]
    assert "Bull → Bear" in new[0].detail and new[0].activity == est
    assert not book.observe(
        [option(-1, size=3000, volume=4513, activity=est)], NOW + timedelta(seconds=1)
    )
    assert book.unread == 2
    # Opposing options within one poll do not constitute a temporal reversal.
    book = AlertBook()
    assert not book.observe([option(1, 800), option(2, 800, bear=True)], NOW)
    assert [a.kind for a in book.observe([option(0, 700)], NOW)] == [AlertKind.REPEAT]
    later = NOW + timedelta(minutes=6)
    assert not book.observe([option(-360, 800, bear=True)], later)


def test_whales_require_individual_fresh_observations() -> None:
    book = AlertBook()
    assert not book.observe(
        [
            option(100, 2000),
            option(-2, 2000),
            option(0, 2000, activity=ActivityKind.BACKFILL),
            option(3, 2000, activity=ActivityKind.UNKNOWN),
            option(4, 2000, activity=ActivityKind.ESTIMATE),
        ],
        NOW,
    )
    assert book.observe([option(2, 2000)], NOW)[0].kind == AlertKind.WHALE
    assert [a.kind for a in book.observe([option(1, 2000)], NOW)] == [AlertKind.REPEAT]
    sh = classify_share_print(
        print_id="s", symbol="NVDA", source_symbol="NVDA", timestamp=NOW, price=150, size=10000
    )
    assert book.observe([sh], NOW)[0].kind == AlertKind.WHALE
    assert not book.observe([sh], NOW)


async def test_desktop_dispatch_uses_arguments_and_handles_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tapewatch.alerts.sys.platform", "darwin")
    message = 'SPY "test"'
    cmd = desktop_command(message)
    assert cmd and cmd[-1] == message and message not in cmd[2]
    proc = AsyncMock()
    proc.returncode = 0
    proc.wait.return_value = 0
    mock = AsyncMock(return_value=proc)
    monkeypatch.setattr("tapewatch.alerts.asyncio.create_subprocess_exec", mock)
    assert await send_desktop(message)
    assert mock.call_args.args == tuple(cmd)
    mock.side_effect = FileNotFoundError
    assert not await send_desktop(message)


def test_filters_are_inclusive_and_handle_missing_data() -> None:
    op = option(0)
    filters = OptionFilters(20000, 2, 2, Moneyness.ATM, 3)
    assert filters.matches(op)
    variations: list[dict[str, object]] = [
        {"premium": 19999},
        {"dte": 1},
        {"dte": 3},
        {"volume": 1199},
        {"open_interest": 0},
        {"tags": ("OTM",)},
    ]
    for update in variations:
        assert not filters.matches(op.model_copy(update=update))
    assert OptionFilters(max_dte=0).matches(op.model_copy(update={"dte": 0}))
    assert not OptionFilters(max_dte=0).matches(op)
    for value in [-1, math.inf, math.nan]:
        with pytest.raises(ValueError):
            OptionFilters(min_premium=value)
    with pytest.raises(ValueError):
        OptionFilters(min_dte=2, max_dte=1)


def test_vwap_directional_premium_and_strike_totals() -> None:
    sh = classify_share_print(
        print_id="s",
        symbol="SPY",
        source_symbol="SPY",
        timestamp=NOW - timedelta(seconds=60),
        price=100,
        size=10,
    )
    sh2 = sh.model_copy(update={"timestamp": NOW, "price": 104, "size": 30})
    opts = [
        option(0, bear=True),
        option(60),
        option(10).model_copy(
            update={"expiration": EXP + timedelta(days=7), "sentiment": Sentiment.NEUTRAL}
        ),
    ]
    series = flow_series([sh2, sh], opts, 3)
    assert series and len(series.points) == 3
    assert series.points[1].vwap == 100 and series.points[-1].vwap == 103
    assert series.points[1].bullish == 20000 and series.points[1].bearish == 0
    assert series.points[-1].bearish == series.points[-1].bullish == 20000
    assert strike_totals(opts) == {(100.25, EXP): 40000, (100.25, EXP + timedelta(days=7)): 20000}
    assert flow_series([], [], 4) is None
    one = flow_series([], [option(0)], 1)
    assert one and one.points[0].price is None and one.points[0].vwap is None
    snap = TickerSnapshot(
        symbol="SPY", spot_symbol="SPY", tape_symbol="SPY", share_bull_dollars=500
    )
    assert not snap.divergent
    snap.option_bear_dollars = 300
    assert snap.divergent
    snap.option_bull_dollars = 300
    assert not snap.divergent


def test_gamma_unit_coverage_and_repriced_flip() -> None:
    call = OptionChainLeg(
        contract_symbol="C95",
        contract_type="CALL",
        strike=95,
        expiration=EXP,
        open_interest=100,
        implied_volatility=0.3,
        gamma=0.05,
    )
    put = call.model_copy(
        update={"contract_symbol": "P105", "contract_type": "PUT", "strike": 105, "gamma": 0.02}
    )
    chain = OptionChainSnapshot(
        symbol="SPY",
        source_symbol="SPY",
        spot_price=100,
        expiration=EXP,
        dte=30,
        rows=(OptionChainRow(strike=95, call=call), OptionChainRow(strike=105, put=put)),
    )
    report = gamma_report(chain)
    assert report.net == pytest.approx(30000)
    assert report.strikes[1].puts == -20000
    assert report.concentrations[0].strike == 95
    # Equal IV and OI imply equal densities at the geometric mean adjusted for carry.
    expected = math.sqrt(95 * 105) * math.exp(-(0.045 + 0.3**2 / 2) * 30 / 365)
    assert report.flip == pytest.approx(expected)
    single = chain.model_copy(update={"rows": chain.rows[:1]})
    assert gamma_report(single).flip is None
    assert not gamma_report(single.model_copy(update={"spot_price": 0})).included
    missing = put.model_copy(update={"implied_volatility": None})
    partial = chain.model_copy(
        update={"rows": (chain.rows[0], OptionChainRow(strike=105, put=missing))}
    )
    assert gamma_report(partial).flip is None and gamma_report(partial).net == report.net
    unavailable = call.model_copy(
        update={"strike": 110, "implied_volatility": None, "gamma": None, "open_interest": 50}
    )
    partial = chain.model_copy(
        update={"rows": (*chain.rows, OptionChainRow(strike=110, call=unavailable))}
    )
    covered = gamma_report(partial)
    assert covered.covered_oi == 200 and covered.total_oi == 250
    assert covered.strikes[-1].calls is None
    assert covered.flip == report.flip and covered.net == report.net


def test_last_capture_uses_only_observations_within_the_rolling_window(tmp_path: Path) -> None:
    storage = TapeStorage(tmp_path / "hot.db")
    latest = option(60, activity=ActivityKind.ESTIMATE)
    inside = option(1859)
    storage.save_options(
        [
            latest,
            inside,
            option(1860),
            option(10, activity=ActivityKind.BACKFILL),
            option(-1),
            option(5, activity=ActivityKind.UNKNOWN),
            option(3).model_copy(update={"symbol": "NVDA"}),
        ]
    )
    window = storage.latest_observations(["SPY"], NOW, 30)
    assert {op.id for op in window} == {latest.id, inside.id}
    assert not storage.latest_observations(["QQQ"], NOW, 30)
    storage.close()


def test_session_archive_et_dst_bounds_and_contract(tmp_path: Path) -> None:
    storage = TapeStorage(tmp_path / "recording.sqlite")
    start = datetime(2026, 11, 1, 0, 0, tzinfo=ET).astimezone(UTC)
    rows = [
        option(i).model_copy(update={"timestamp": start + timedelta(hours=i)})
        for i in (-1, 0, 24, 25)
    ]
    extra = option(3, contract="OTHER", volume=9999).model_copy(update={"timestamp": start})
    storage.save_options(rows + [extra])
    assert storage.recorded_days(["SPY"]) == [
        date(2026, 11, 2),
        date(2026, 11, 1),
        date(2026, 10, 31),
    ]
    _, nov = storage.recording(["SPY"], start.astimezone(ET).date(), contract="TEST100C")
    assert {e.id for e in nov} == {rows[1].id, rows[2].id}
    assert len(storage.recording(["SPY"], contract="TEST100C")[1]) == 4
    assert storage.volume_baselines(["SPY"], date(2026, 11, 1)) == {"TEST100C": 1200, "OTHER": 9999}
    assert storage.recording(["NVDA"], contract="TEST100C") == ([], [])
    storage.close()


def test_replay_is_chronological_and_speed_changes_preserve_position() -> None:
    replay = Replay([option(0), option(60), option(50), option(50, contract="OTHER")])
    assert replay.position == 0 and replay.count == 1
    replay.advance(5)
    replay.speed = 5
    replay.advance(1)
    assert replay.count == 3 and replay.timestamp == NOW - timedelta(seconds=50)
    replay.paused = True
    replay.advance(100)
    assert replay.position == 10
    replay.step(-1)
    assert replay.count == 1
    replay.paused = False
    replay.speed = 20
    replay.advance(3.1)
    assert replay.finished and replay.count == 4
    replay.seek(-10)
    assert replay.count == 1
    with pytest.raises(ValueError):
        Replay([])


def test_replay_page_preserves_order_and_deduplicates_pending_rows(tmp_path: Path) -> None:
    store = TapeStorage(tmp_path / "page.db")
    earlier, later, pending = option(10), option(5), option(1)
    share = classify_share_print(
        print_id=earlier.id,
        symbol="SPY",
        source_symbol="SPY",
        timestamp=earlier.timestamp,
        price=200,
        size=500,
    )
    store.save_options([earlier, later])
    store.save_shares([share])
    entries = store.replay_index(["SPY"], NOW.date(), [later, later, pending])
    assert len(entries) == 4 and sum(isinstance(e, RecordingRef) for e in entries) == 2
    replay = Replay(entries)
    assert replay.count == 2
    assert store.replay_page(replay.events[:2]) == [share, earlier]
    assert store.replay_page(replay.events[2:]) == [later, pending]
    assert store.load_options() == [later, earlier]
    store.close()


def test_proxy_is_identified_on_the_tape_and_desktop() -> None:
    op = option(0, 2000).model_copy(update={"symbol": "SPX"})
    assert op.display_symbol == "SPX*"
    (alert,) = AlertBook().observe([op], NOW)
    assert "SPX via SPY" in alert.message
