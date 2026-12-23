"""Settings, symbol validation/index-proxy mapping, and persistent watchlist store."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_TICKERS: tuple[str, ...] = (
    "DJI",
    "SPY",
    "QQQ",
    "NVDA",
    "META",
    "TSLA",
    "AMZN",
    "MSFT",
)

# Cash indices lack tradeable equity share prints or standard retail options chains on free feeds;
# display the true index level from spot_symbol while routing shares & options tape to its liquid
# ETF proxy with an explicit badge so no pane is ever blank.
INDEX_PROXIES: dict[str, tuple[str, str]] = {
    "DJI": ("^DJI", "DIA"),
    "^DJI": ("^DJI", "DIA"),
    "SPX": ("^GSPC", "SPY"),
    "^GSPC": ("^GSPC", "SPY"),
    "NDX": ("^NDX", "QQQ"),
    "^NDX": ("^NDX", "QQQ"),
    "RUT": ("^RUT", "IWM"),
    "^RUT": ("^RUT", "IWM"),
    "VIX": ("^VIX", "VIXY"),
    "^VIX": ("^VIX", "VIXY"),
}

_SYMBOL_RE = re.compile(r"^\^?[A-Z][A-Z0-9.\-]{0,9}$")


@dataclass(frozen=True)
class SymbolSpec:
    display: str
    spot_symbol: str
    tape_symbol: str

    @property
    def is_proxy(self) -> bool:
        return self.spot_symbol != self.tape_symbol


def normalize_symbol(raw: str) -> str:
    """Validate and normalize a ticker symbol (strips whitespace and leading '$')."""
    cleaned = raw.strip().upper().lstrip("$")
    if not cleaned or not _SYMBOL_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid ticker symbol {raw!r}: use 1-10 letters/digits (e.g. NVDA, SPY, BRK.B, DJI)."
        )
    # Canonicalize ^DJI -> DJI for cleaner UX when user types either
    if cleaned == "^DJI":
        return "DJI"
    return cleaned


def resolve_symbol(symbol: str) -> SymbolSpec:
    """Resolve user-facing symbol to spot quote symbol and tradeable tape/options symbol."""
    norm = normalize_symbol(symbol)
    if norm in INDEX_PROXIES:
        spot, tape = INDEX_PROXIES[norm]
        return SymbolSpec(display=norm, spot_symbol=spot, tape_symbol=tape)
    return SymbolSpec(display=norm, spot_symbol=norm, tape_symbol=norm)


def ticker_label(symbol: str) -> str:
    """Identify the traded ETF when showing a cash index in the scanner."""
    proxy = INDEX_PROXIES.get(symbol)
    return f"{symbol} via {proxy[1]}" if proxy else symbol


def parse_ticker_input(raw: str) -> list[str]:
    """Parse comma- or space-separated ticker input into unique normalized symbols."""
    parts = re.split(r"[\s,;]+", raw.strip())
    result: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if not part:
            continue
        sym = normalize_symbol(part)
        if sym not in seen:
            seen.add(sym)
            result.append(sym)
    if not result:
        raise ValueError("Enter at least one ticker symbol (e.g. AMD or AMD, PLTR).")
    return result


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    provider: Literal["auto", "yahoo", "polygon", "alpaca"] = Field(
        default="auto", alias="TAPEWATCH_PROVIDER"
    )
    massive_api_key: str | None = Field(default=None, alias="MASSIVE_API_KEY")
    polygon_api_key: str | None = Field(default=None, alias="POLYGON_API_KEY")
    alpaca_api_key: str | None = Field(default=None, alias="ALPACA_API_KEY")
    alpaca_secret_key: str | None = Field(default=None, alias="ALPACA_SECRET_KEY")

    quote_interval: float = Field(default=3.0, ge=1.0, le=60.0, alias="TAPEWATCH_QUOTE_INTERVAL")
    options_interval: float = Field(
        default=8.0, ge=2.0, le=120.0, alias="TAPEWATCH_OPTIONS_INTERVAL"
    )
    max_prints: int = Field(default=5_000, ge=100, le=50_000, alias="TAPEWATCH_MAX_PRINTS")
    watchlist_path: Path | None = Field(default=None, alias="TAPEWATCH_WATCHLIST_PATH")
    db_path: Path | None = Field(default=None, alias="TAPEWATCH_DB_PATH")

    @property
    def effective_polygon_key(self) -> str | None:
        return self.massive_api_key or self.polygon_api_key

    @property
    def resolved_watchlist_path(self) -> Path:
        if self.watchlist_path is not None:
            return self.watchlist_path.expanduser()
        return Path.home() / ".config" / "tapewatch" / "watchlist.json"

    @property
    def resolved_db_path(self) -> Path:
        if self.db_path is not None:
            return self.db_path.expanduser()
        return Path.home() / ".local" / "share" / "tapewatch" / "tape.db"


class WatchlistStore:
    """Atomic JSON persistence for the user's ticker watchlist."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> list[str]:
        if not self.path.exists():
            default = list(DEFAULT_TICKERS)
            self.save(default)
            return default
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            raw_list = data.get("tickers", []) if isinstance(data, dict) else data
            if not isinstance(raw_list, list):
                raise ValueError("watchlist must be a list")
            cleaned: list[str] = []
            seen: set[str] = set()
            for item in raw_list:
                if not isinstance(item, str):
                    continue
                try:
                    sym = normalize_symbol(item)
                except ValueError:
                    continue
                if sym not in seen:
                    seen.add(sym)
                    cleaned.append(sym)
            return cleaned or list(DEFAULT_TICKERS)
        except (OSError, ValueError, json.JSONDecodeError):
            # Recover safely from a corrupt file without destroying user access
            return list(DEFAULT_TICKERS)

    def save(self, tickers: list[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deduped: list[str] = []
        seen: set[str] = set()
        for t in tickers:
            sym = normalize_symbol(t)
            if sym not in seen:
                seen.add(sym)
                deduped.append(sym)
        tmp = self.path.with_suffix(".json.tmp")
        payload = json.dumps({"version": 1, "tickers": deduped}, indent=2) + "\n"
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path)

    def add(self, symbols: list[str]) -> tuple[list[str], list[str]]:
        current = self.load()
        added: list[str] = []
        for sym in symbols:
            norm = normalize_symbol(sym)
            if norm not in current:
                current.append(norm)
                added.append(norm)
        if added:
            self.save(current)
        return current, added

    def remove(self, symbol: str) -> tuple[list[str], bool]:
        norm = normalize_symbol(symbol)
        current = self.load()
        if norm not in current:
            return current, False
        updated = [t for t in current if t != norm]
        self.save(updated)
        return updated, True
