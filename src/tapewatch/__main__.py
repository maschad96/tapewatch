"""CLI entry point for Tapewatch TUI and live health/watchlist commands."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from tapewatch.app import TapeWatchApp
from tapewatch.config import Settings, WatchlistStore, parse_ticker_input
from tapewatch.providers import build_provider


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tapewatch",
        description=(
            "Real-time equities shares & options tape TUI with bullish/bearish flow analysis."
        ),
    )
    p.add_argument(
        "--tickers",
        help="Comma-separated tickers for this session (e.g. DJI,SPY,QQQ,NVDA,META,TSLA,AMZN,MSFT)",
    )
    p.add_argument(
        "--provider",
        choices=["auto", "yahoo", "polygon", "alpaca"],
        help="Override market data provider",
    )
    p.add_argument("--health", action="store_true", help="Run live feed health check and exit")
    p.add_argument("--list", action="store_true", help="Print saved watchlist and exit")
    p.add_argument("--add", help="Add comma-separated tickers to saved watchlist and exit")
    p.add_argument("--remove", help="Remove a ticker from saved watchlist and exit")
    return p


async def _run_health(settings: Settings, symbols: list[str]) -> int:
    provider = build_provider(settings)
    try:
        report = await provider.health_check(symbols)
        print(json.dumps(report.model_dump(), indent=2))
        return 0 if report.ok else 1
    finally:
        await provider.close()


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)

    overrides: dict[str, str] = {}
    if args.provider:
        overrides["TAPEWATCH_PROVIDER"] = args.provider
    settings = Settings(**overrides)  # type: ignore[arg-type]
    store = WatchlistStore(settings.resolved_watchlist_path)

    if args.list:
        print(" ".join(store.load()))
        return

    if args.add:
        syms = parse_ticker_input(args.add)
        updated, added = store.add(syms)
        print(f"Added: {', '.join(added) if added else '(none — already present)'}")
        print(f"Watchlist ({len(updated)}): {', '.join(updated)}")
        return

    if args.remove:
        syms = parse_ticker_input(args.remove)
        for s in syms:
            updated, ok = store.remove(s)
            print(f"{'Removed' if ok else 'Not found'}: {s}")
        print(f"Watchlist ({len(store.load())}): {', '.join(store.load())}")
        return

    tickers_override = parse_ticker_input(args.tickers) if args.tickers else None

    if args.health:
        syms = tickers_override or store.load()
        code = asyncio.run(_run_health(settings, syms))
        sys.exit(code)

    app = TapeWatchApp(settings=settings, tickers_override=tickers_override)
    app.run()


if __name__ == "__main__":
    main()
