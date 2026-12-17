"""Abstract async market data provider contract."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable

from tapewatch.models import OptionPrint, ProviderHealth, SharePrint, TickerSnapshot


class DataProvider(ABC):
    """Unified async interface for live shares & options tape providers."""

    name: str = "base"

    @abstractmethod
    async def close(self) -> None:
        """Gracefully close HTTP clients and streaming sockets."""

    @abstractmethod
    async def health_check(self, symbols: list[str]) -> ProviderHealth:
        """Verify live provider connectivity and measure latency."""

    @abstractmethod
    async def validate_symbol(self, symbol: str) -> tuple[bool, str]:
        """Confirm a symbol resolves to a real market instrument."""

    @abstractmethod
    async def fetch_quotes(
        self,
        symbols: list[str],
        existing: dict[str, TickerSnapshot],
    ) -> tuple[dict[str, TickerSnapshot], list[SharePrint]]:
        """Fetch latest quotes and emit any newly observed volume-delta share prints."""

    @abstractmethod
    async def fetch_initial_shares(
        self,
        symbols: list[str],
        snapshots: dict[str, TickerSnapshot],
    ) -> list[SharePrint]:
        """Backfill recent real session share prints (and compute session VWAP)."""

    @abstractmethod
    async def fetch_options_tape(
        self,
        symbols: list[str],
        snapshots: dict[str, TickerSnapshot],
        initial: bool = False,
    ) -> list[OptionPrint]:
        """Fetch live options prints (backfill on initial=True, live volume deltas thereafter)."""

    async def stream_live_shares(
        self,
        get_symbols: Callable[[], list[str]],
        get_snapshots: Callable[[], dict[str, TickerSnapshot]],
    ) -> AsyncIterator[tuple[TickerSnapshot | None, SharePrint | None]]:
        """Optional live WebSocket stream yielding updated snapshots and share prints."""
        if False:  # pragma: no cover - async generator protocol
            yield (None, None)
