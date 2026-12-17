<div align="center">

# ◆ TAPEWATCH

**A real-time terminal UI for monitoring live Equities Shares & Options tapes side by side — with institutional order-flow Bullish / Bearish classification.**

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-38bdf8?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Textual TUI](https://img.shields.io/badge/UI-Textual%20TUI-a855f7?style=flat-square)](https://textual.textualize.io/)
[![Live Data](https://img.shields.io/badge/feed-Yahoo%20WS%20%7C%20Polygon%20%7C%20Alpaca-22c55e?style=flat-square)](#-market-data-providers)
[![Typed](https://img.shields.io/badge/mypy-strict-38bdf8?style=flat-square)](#development--testing)
[![License: MIT](https://img.shields.io/badge/license-MIT-94a3b8?style=flat-square)](LICENSE)

<br />

<img src="docs/images/hero-split-tape.png" alt="Tapewatch split-pane Shares Tape and Options Tape TUI" width="100%" />

</div>

---

## Why Tapewatch

Most free market monitors dump delayed prices in a single flat table and leave you guessing whether volume is accumulation or distribution. **Tapewatch** puts a prop-desk style split tape straight in your terminal:

- **Dedicated Split Panes** — Watch the **Shares Tape** (equities time & sales) and **Options Tape** (multi-expiry unusual flow & contracts) simultaneously in separate 50/50 panes, or zoom either pane full-screen with `s` / `o`.
- **Bullish vs. Bearish Order-Flow Engine** — Classifies every print in real time using the **Lee-Ready Quote/Tick Rule** for equities and **Quote Rule × Call/Put** directional mapping for options, tagging `WHALE`, `BLOCK`, `SWEEP`, `UNUS` (`Vol > OI`), and `0DTE` activity.
- **Instant Watchlist Control** — Comes preloaded with `DJI`, `SPY`, `QQQ`, `NVDA`, `META`, `TSLA`, `AMZN`, and `MSFT`. Press `a` to live-validate and add any ticker(s) or `x` to remove them; changes persist atomically to disk.
- **Zero-Key Live Data Out of the Box** — Streams live Yahoo Finance WebSocket ticks + batched REST quotes, 1-minute intraday backfill with VWAP, and multi-expiry options chains with no API key required — and upgrades seamlessly to **Massive/Polygon** or **Alpaca** when you drop keys into `.env`.
- **Transparent Classification Inspector** — Highlight any row in either pane to see *why* it was scored bullish, bearish, or neutral (price vs. NBBO, VWAP position, IV, Vol/OI, and Call vs. Put dollar totals).

---

## Visual Tour

### Single-Ticker Deep Dive (`1`–`9` or click any chip)

Focus any watched symbol to isolate its Shares Tape, Options Tape, net flow balance, and per-print breakdown:

<p align="center">
  <img src="docs/images/focused-nvda.png" alt="Focused NVDA Shares and Options Tape view" width="100%" />
</p>

### Interactive Watchlist & Built-In Order-Flow Legend

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/images/add-ticker-modal.png" alt="Add Tickers modal with live validation" width="100%" />
      <p align="center"><sub><b>Press <code>a</code></b> — Add one or more symbols (comma or space separated), verified live before saving to <code>~/.config/tapewatch/watchlist.json</code>.</sub></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/images/order-flow-legend.png" alt="Order-Flow Legend and Keyboard Shortcuts modal" width="100%" />
      <p align="center"><sub><b>Press <code>?</code></b> — Built-in order-flow classification matrix, index proxy mapping, and full keyboard shortcut cheat sheet.</sub></p>
    </td>
  </tr>
</table>

---

## Quick Start

```bash
git clone https://github.com/maschad96/tapewatch.git
cd tapewatch
python3 -m venv .venv
.venv/bin/pip install -e .
./tapewatch
```

> **Tip:** Run inside a terminal at `140+` columns wide (e.g., iTerm2, Ghostty, WezTerm, Kitty) for the cleanest side-by-side split view, or press `s` / `o` to zoom either tape on narrower windows.

### CLI Utilities

```bash
# Run a live connectivity, latency, and options-chain health check
./tapewatch --health

# Launch with an ad-hoc ticker set for one session
./tapewatch --tickers DJI,SPY,QQQ,NVDA,AMD,PLTR

# Manage your persistent watchlist from the command line
./tapewatch --list
./tapewatch --add AMD,PLTR,IWM
./tapewatch --remove PLTR
```

---

## Keyboard Shortcuts

| Key | Action |
| :---: | :--- |
| `a` | **Add ticker(s)** — validates against live feed and saves immediately |
| `x` / `d` | **Remove ticker** — pick from watchlist modal and purge from tape |
| `0` | Show unified tape across **ALL** watched tickers |
| `1` – `9` | Focus ticker `#1` through `#9` (or click any watchlist chip) |
| `[` / `]` | Step to previous / next ticker in the watchlist |
| `f` | Cycle sentiment filter: `ALL` → `BULLISH` → `BEARISH` → `UNUSUAL` |
| `s` / `o` | Toggle full-width zoom on **Shares Tape** / **Options Tape** |
| `p` | **Pause / Resume** scrolling (buffers incoming live prints while paused) |
| `r` | Force an immediate quotes & options chain refresh |
| `?` | Open the Order-Flow Legend & Shortcuts overlay |
| `q` | Clean graceful shutdown (closes WebSockets & flushes SQLite WAL) |

---

## How Bullish vs. Bearish Flow Is Identified

### Shares Tape (Lee-Ready Order Flow)

| Execution vs. NBBO | Side | Signal | Meaning |
| :--- | :---: | :---: | :--- |
| `price > ask` | `AA` | `▲▲BULL` | Aggressive buyer lifting through the offer (`SWEEP` if ≥ $75K) |
| `price >= ask` (or upper spread) | `ASK` | `▲ BULL` / `▲▲BULL` | Aggressive buyer paying the ask (`▲▲BULL` on blocks ≥ $250K) |
| `price < bid` | `BB` | `▼▼BEAR` | Aggressive seller hitting through the bid (`SWEEP` if ≥ $75K) |
| `price <= bid` (or lower spread) | `BID` | `▼ BEAR` / `▼▼BEAR` | Aggressive seller hitting the bid (`▼▼BEAR` on blocks ≥ $250K) |
| Mid-spread / 1-min backfill bars | `UP` / `DN` / `MID` | `▲ BULL` / `▼ BEAR` / `· NEUT` | Tick rule vs. open / prior print (`▲▲`/`▼▼` on ≥ 0.15% 1m move) |

**Shares tags:** `WHALE` (≥ $1M live print) · `BLOCK` (≥ $250K or ≥ 10K shares) · `SWEEP` (through NBBO) · `HEAVY` (≥ $50M 1m bar) · `WS` (live WebSocket tick) · `EXT` (pre/post-market).

### Options Tape (Quote Rule × Contract Type)

| Contract | Execution Side | Signal | Rationale |
| :---: | :---: | :---: | :--- |
| **CALL** | `ASK` / `AA` | `▲ BULL` / `▲▲BULL` | Aggressive call buying (upside directional bet) |
| **PUT** | `BID` / `BB` | `▲ BULL` / `▲▲BULL` | Aggressive put selling (bullish floor / short put positioning) |
| **PUT** | `ASK` / `AA` | `▼ BEAR` / `▼▼BEAR` | Aggressive put buying (downside protection or bearish bet) |
| **CALL** | `BID` / `BB` | `▼ BEAR` / `▼▼BEAR` | Aggressive call selling (capped upside / overwriting) |
| **CALL / PUT** | `MID` | `· NEUT` | Crossed near midpoint without clear aggressor |

**Options tags:** `WHL` (≥ $250K premium) · `SWP` (≥ $50K through NBBO) · `UNUS` (`Vol > 1.25× OI` & `Vol ≥ 500`) · `0DTE` · `OTM` / `ATM` / `ITM`.

### Automatic Index Proxy Mapping

Cash indices don't have direct equity share trades on standard public feeds. Tapewatch automatically displays the **true live index level** in the watchlist while routing its shares & options tapes through the matching liquid ETF (clearly marked with `*`):

| Watchlist Symbol | Live Spot Quote | Tradeable Shares & Options Tape |
| :---: | :---: | :---: |
| `DJI` (`DJI*`) | `^DJI` (Dow Jones Industrial Average) | `DIA` |
| `SPX` (`SPX*`) | `^GSPC` (S&P 500 Index) | `SPY` |
| `NDX` (`NDX*`) | `^NDX` (Nasdaq-100 Index) | `QQQ` |
| `RUT` (`RUT*`) | `^RUT` (Russell 2000 Index) | `IWM` |
| `VIX` (`VIX*`) | `^VIX` (Cboe Volatility Index) | `VIXY` |

---

## Market Data Providers

Tapewatch works **out of the box with zero API keys** via **Yahoo Finance** (`wss://streamer.finance.yahoo.com` live protobuf WebSocket + batched REST quotes, 1-minute intraday backfill, and multi-expiry options chains).

To upgrade to tick-level SIP equities and OPRA options feeds, copy [`.env.example`](.env.example) to `.env` and configure a provider key (sent strictly via `Authorization` / API headers — never embedded in URLs):

| Provider | Environment Variables | Capabilities |
| :--- | :--- | :--- |
| **Yahoo Finance** *(default)* | *(none required)* | Live WebSocket share ticks, batched quotes, 1m intraday + VWAP, multi-expiry options delta tape |
| **Massive / Polygon.io** | `MASSIVE_API_KEY` or `POLYGON_API_KEY` | Tick-level SIP trades + OPRA options snapshots (auto-selected when key is present) |
| **Alpaca Markets v2** | `ALPACA_API_KEY` + `ALPACA_SECRET_KEY` | Real-time IEX/SIP latest trades & NBBO snapshots + options fallback |

Force a specific provider anytime with `TAPEWATCH_PROVIDER=yahoo|polygon|alpaca` or `--provider`.

---

## Architecture

```text
src/tapewatch/
├── __main__.py          # CLI entry point (--health, --tickers, --add, --remove, --list)
├── app.py               # Textual async app: dual tables, live polling, pause buffer, zoom, modals
├── widgets.py           # HeaderPulseBar, TickerChip, SentimentInspector, Add/Remove/Help modals
├── styles.tcss          # Dark trading-desk stylesheet (50/50 split grid, semantic flow palette)
├── classifier.py        # Lee-Ready equities + Options Quote Rule bullish/bearish engine
├── models.py            # Strict Pydantic v2 domain models & flow rollup scoring
├── config.py            # pydantic-settings, symbol validation, index proxies, atomic watchlist store
├── storage.py           # SQLite WAL ring-buffer cache (~/.local/share/tapewatch/tape.db)
└── providers/
    ├── base.py          # Async DataProvider contract
    ├── yahoo.py         # Pure-Python Yahoo protobuf WS streamer + REST quotes/charts/options
    ├── polygon.py       # Massive / Polygon.io SIP + OPRA adapter
    └── alpaca.py        # Alpaca Markets v2 adapter
```

---

## Development & Testing

```bash
# Install with dev tools
.venv/bin/pip install pytest pytest-asyncio mypy ruff
.venv/bin/pip install --no-build-isolation --no-deps -e .

# Lint, strict typecheck, and run unit + live Yahoo + headless Textual Pilot E2E tests
.venv/bin/ruff check src tests
.venv/bin/mypy src tests
.venv/bin/pytest -v
```

---

## Disclaimer

Tapewatch is an informational market-data and order-flow visualization tool. Order-flow classifications (bullish/bearish heuristics derived from NBBO quotes, ticks, and option chain volumes) are approximations and **not financial advice**. Always verify quotes and executions directly with your broker.

## License

MIT — see [LICENSE](LICENSE).
