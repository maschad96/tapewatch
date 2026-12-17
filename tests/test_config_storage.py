"""Tests for symbol resolution, watchlist JSON persistence, and SQLite tape storage."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from tapewatch.classifier import classify_option_print, classify_share_print
from tapewatch.config import (
    DEFAULT_TICKERS,
    WatchlistStore,
    normalize_symbol,
    parse_ticker_input,
    resolve_symbol,
)
from tapewatch.storage import TapeStorage


def test_symbol_normalization_and_index_proxies() -> None:
    assert normalize_symbol(" $nvda ") == "NVDA"
    assert normalize_symbol("^dji") == "DJI"
    assert parse_ticker_input("amd, pltr  $iwm, amd") == ["AMD", "PLTR", "IWM"]

    dji = resolve_symbol("DJI")
    assert dji.display == "DJI"
    assert dji.spot_symbol == "^DJI"
    assert dji.tape_symbol == "DIA"
    assert dji.is_proxy is True

    nvda = resolve_symbol("nvda")
    assert nvda.spot_symbol == "NVDA"
    assert nvda.tape_symbol == "NVDA"
    assert nvda.is_proxy is False

    with pytest.raises(ValueError):
        normalize_symbol("bad ticker!!!")
    with pytest.raises(ValueError):
        parse_ticker_input("   ")


def test_watchlist_persistence_and_corrupt_recovery(tmp_path: Path) -> None:
    p = tmp_path / "watchlist.json"
    store = WatchlistStore(p)

    initial = store.load()
    assert initial == list(DEFAULT_TICKERS)
    assert p.exists()

    updated, added = store.add(["AMD", "PLTR", "NVDA"])
    assert added == ["AMD", "PLTR"]
    assert updated[-2:] == ["AMD", "PLTR"]
    assert WatchlistStore(p).load() == updated

    updated2, removed = store.remove("PLTR")
    assert removed is True
    assert "PLTR" not in updated2
    assert WatchlistStore(p).load() == updated2

    # Corrupt file recovers cleanly to defaults
    p.write_text("{corrupt json", encoding="utf-8")
    assert store.load() == list(DEFAULT_TICKERS)


def test_sqlite_tape_storage_roundtrip_and_purge(tmp_path: Path) -> None:
    db = TapeStorage(tmp_path / "tape.db", max_per_table=10)
    now = datetime(2026, 12, 16, 16, 0, tzinfo=UTC)
    s1 = classify_share_print(
        print_id="sh1",
        symbol="NVDA",
        source_symbol="NVDA",
        timestamp=now,
        price=123.5,
        size=2000,
        bid=123.4,
        ask=123.5,
    )
    o1 = classify_option_print(
        print_id="op1",
        symbol="NVDA",
        source_symbol="NVDA",
        contract_symbol="NVDA261218C00125000",
        contract_type="CALL",
        strike=125.0,
        expiration=date(2026, 12, 18),
        timestamp=now,
        price=3.1,
        size=400,
        bid=3.0,
        ask=3.1,
        volume=1200,
        open_interest=300,
        today=date(2026, 12, 16),
    )
    db.save_shares([s1])
    db.save_options([o1])

    assert [p.id for p in db.load_shares(["NVDA"])] == ["sh1"]
    assert [p.id for p in db.load_options(["NVDA"])] == ["op1"]

    db.purge_symbol("NVDA")
    assert db.load_shares(["NVDA"]) == []
    assert db.load_options(["NVDA"]) == []
    db.close()
