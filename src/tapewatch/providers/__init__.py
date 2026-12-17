"""Market data provider factory."""

from __future__ import annotations

from tapewatch.config import Settings
from tapewatch.providers.alpaca import AlpacaProvider
from tapewatch.providers.base import DataProvider
from tapewatch.providers.polygon import PolygonProvider
from tapewatch.providers.yahoo import YahooProvider


def build_provider(settings: Settings) -> DataProvider:
    """Select the highest-fidelity configured provider (defaults to free live Yahoo)."""
    choice = settings.provider
    if choice == "polygon" or (choice == "auto" and settings.effective_polygon_key):
        if not settings.effective_polygon_key:
            raise ValueError(
                "TAPEWATCH_PROVIDER=polygon requires MASSIVE_API_KEY or POLYGON_API_KEY"
            )
        return PolygonProvider(settings.effective_polygon_key)

    if choice == "alpaca" or (
        choice == "auto" and settings.alpaca_api_key and settings.alpaca_secret_key
    ):
        if not (settings.alpaca_api_key and settings.alpaca_secret_key):
            raise ValueError(
                "TAPEWATCH_PROVIDER=alpaca requires ALPACA_API_KEY and ALPACA_SECRET_KEY"
            )
        return AlpacaProvider(settings.alpaca_api_key, settings.alpaca_secret_key)

    return YahooProvider()


__all__ = ["DataProvider", "YahooProvider", "PolygonProvider", "AlpacaProvider", "build_provider"]
