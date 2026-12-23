"""Named scanner persistence and independent alert rule behavior."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_scanner import NOW, option

from tapewatch.alerts import AlertBook, AlertKind
from tapewatch.classifier import classify_share_print
from tapewatch.models import ActivityKind, SentimentFilter
from tapewatch.preferences import AlertRule, Preferences, PreferenceStore, Scan
from tapewatch.scanner import Moneyness, OptionFilters


def test_local_preferences_round_trip_and_invalid_settings_remain_untouched(tmp_path: Path) -> None:
    store = PreferenceStore(tmp_path / "watchlist.json")
    assert store.path == tmp_path / "preferences.json"
    assert store.load() == Preferences() and not store.path.exists()
    scan = Scan(OptionFilters(25000, 0, 0, Moneyness.ATM, 2.5), SentimentFilter.BULLISH)
    prefs = Preferences(zoom="options", sidebar=True).with_scanner("0DTE Momentum", scan)
    rule = AlertRule(scanner="0DTE Momentum", repeat_count=4)
    prefs = prefs.with_rule("SPY", rule)
    store.save(prefs)
    assert store.load() == prefs
    assert store.load().scan.filters.moneyness == Moneyness.ATM
    assert store.load().rule_for("NVDA") == AlertRule()
    with pytest.raises(ValueError, match="SPY"):
        prefs.without_scanner("0DTE Momentum")
    with pytest.raises(ValueError):
        prefs.with_scanner("0dte Momentum", scan)
    with pytest.raises(ValueError):
        prefs.with_scanner(" ", scan)
    cleaned = prefs.with_rule("SPY", None).without_scanner("0DTE Momentum")
    assert cleaned.active is None and not cleaned.scanners and cleaned.scan == scan
    for invalid in ('{"version": 2}', '{"default_rule":{"scanner":"gone"}}', "invalid"):
        store.path.write_text(invalid)
        blocked = PreferenceStore(tmp_path / "watchlist.json")
        assert blocked.load() == Preferences() and blocked.blocked
        with pytest.raises(OSError):
            blocked.save(Preferences())
        assert store.path.read_text() == invalid


@pytest.mark.parametrize(
    "values",
    [
        {"cooldown": -1},
        {"option_premium": float("nan")},
        {"imbalance_pct": 101},
        {"repeat_count": 1},
        {"share_notional": -20},
        {"reversal_premium": float("inf")},
    ],
)
def test_invalid_alert_rules(values: dict[str, float]) -> None:
    with pytest.raises(ValidationError):
        AlertRule.model_validate(values)


def test_alert_rules_scope_gate_thresholds_and_long_cooldowns() -> None:
    scan = Scan(OptionFilters(10000, 2, 2), SentimentFilter.BULLISH)
    rule = AlertRule(option_premium=15000, scanner="Calls", cooldown=900, repeat_count=0)
    prefs = Preferences().with_scanner("Calls", scan).with_rule("SPY", rule)
    book = AlertBook(prefs)
    share = classify_share_print(
        print_id="s", symbol="SPY", source_symbol="SPY", timestamp=NOW, price=100, size=12000
    )
    other = share.model_copy(update={"symbol": "AMD"})
    assert not book.observe(
        [
            share,
            option(3, 65),
            option(4, 200, bear=True),
            option(5, 3000, activity=ActivityKind.ESTIMATE),
            option(6, 2000, activity=ActivityKind.BACKFILL),
            option(7, 2000).model_copy(update={"dte": 3}),
            option(8, 200).model_copy(update={"symbol": "AMD"}),
        ],
        NOW,
    )
    assert book.observe([other], NOW)[0].trigger == other
    a = option(1, 75)
    assert not a.is_whale
    assert book.observe([a], NOW)[0].trigger == a
    assert not book.observe([option(-600)], NOW + timedelta(seconds=600))
    assert book.observe([option(-900)], NOW + timedelta(seconds=900))[0].kind == AlertKind.WHALE
    assert len(book.history) == 3
    book.configure(
        prefs.with_rule(
            "SPY", AlertRule(option_premium=0, repeat_count=0, reversal_premium=0, share_notional=0)
        )
    )
    assert not book.observe([share, option(0, 10000)], NOW)
    assert len(book.history) == 3


def test_rule_changes_keep_history_but_restart_affected_windows() -> None:
    prefs = Preferences(
        default_rule=AlertRule(
            repeat_count=2, option_premium=0, cooldown=0, reversal_premium=1000, imbalance_pct=50
        )
    )
    book = AlertBook(prefs)
    assert not book.observe([option(8)], NOW)
    book.configure(prefs.with_rule("NVDA", AlertRule()))
    assert book.observe([option(7)], NOW)[0].kind == AlertKind.REPEAT
    assert book.observe([option(6, size=300, bear=True)], NOW)[0].kind == AlertKind.REPEAT
    trigger = option(5, size=500, bear=True)
    hits = book.observe([trigger], NOW)
    assert [h.kind for h in hits] == [AlertKind.REPEAT, AlertKind.REVERSAL]
    assert hits[1].trigger == trigger
    book.configure(prefs.with_rule("SPY", AlertRule(repeat_count=2, cooldown=20)))
    assert not book.observe([option(4)], NOW)
    assert len(book.history) == 4


def test_delayed_repeat_uses_new_observation_for_replay() -> None:
    book = AlertBook()
    earlier = option(4)
    assert not book.observe([option(2), option(1)], NOW)
    (hit,) = book.observe([earlier], NOW)
    assert hit.kind == AlertKind.REPEAT and hit.trigger is earlier
