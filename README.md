<div align="center">

# ◆ TAPEWATCH

**A real-time terminal UI for monitoring live Equities Shares & Options tapes side by side — with institutional order-flow Bullish / Bearish classification.**

[![CI](https://github.com/maschad96/tapewatch/actions/workflows/ci.yml/badge.svg)](https://github.com/maschad96/tapewatch/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-38bdf8?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Textual TUI](https://img.shields.io/badge/UI-Textual%20TUI-a855f7?style=flat-square)](https://textual.textualize.io/)
[![Live Data](https://img.shields.io/badge/feed-Yahoo%20WS%20%7C%20Polygon%20%7C%20Alpaca-22c55e?style=flat-square)](#-market-data-providers)
[![Typed](https://img.shields.io/badge/mypy-strict-38bdf8?style=flat-square)](#development--testing)
[![License: MIT](https://img.shields.io/badge/license-MIT-94a3b8?style=flat-square)](LICENSE)

<br />

<img src="previews/feed-live.png" alt="Midnight split tape with watchlist sparklines and inline premium bars" width="100%" />

<sub>All previews use simulated market activity.</sub>

</div>

---

## Why Tapewatch

Most free market monitors dump delayed prices in a single flat table and leave you guessing whether volume is accumulation or distribution. **Tapewatch** puts a prop-desk style split tape straight in your terminal:

- **Dedicated Split Panes** — Watch the **Shares Tape** (equities time & sales) and **Options Tape** (multi-expiry unusual flow & contracts) in a 45/55 split. Press `s` or `o` to zoom either pane.
- **Activity scanner** — Press `h` for accelerating contracts, `b` for recent alerts or `Enter` on a chain strike for its captured history. A `≠` by a ticker flags opposing shares and options sentiment.
- **Order-flow estimates** — TapeWatch infers direction from quotes and price changes. Source labels identify individual executions, estimated volume changes and historical aggregates.
- **Instant Watchlist Control** — Comes preloaded with `DJI`, `SPY`, `QQQ`, `NVDA`, `META`, `TSLA`, `AMZN`, and `MSFT`. Press `a` to live-validate and add any ticker(s) or `x` to remove them; changes persist atomically to disk.
- **Zero-Key Live Data Out of the Box** — Streams live Yahoo Finance WebSocket ticks + batched REST quotes, 1-minute intraday backfill with VWAP, and multi-expiry options chains with no API key required — and upgrades seamlessly to **Massive/Polygon** or **Alpaca** when you drop keys into `.env`.
- **Transparent Classification Inspector** — Highlight any row in either pane to see *why* it was scored bullish, bearish, or neutral (price vs. NBBO, VWAP position, IV, Vol/OI, and Call vs. Put dollar totals).

---

## Visual Tour

### Reading the tapes

- **Watchlist** — Press `1`–`9` or click a chip to focus a ticker. The sparkline shows up to 17 recent prices, newest at right. Index charts use index quotes. The `S` and `O` arrows show shares and options sentiment.
- **Options flow** — A full bar marks the largest premium among the loaded rows for the current symbol and filter. Half the premium fills half the bar. Loading older rows can change the scale.
- **Activity** — New live rows briefly brighten. The selected row stays highlighted while you inspect it. In Midnight, amber calls out exceptional activity.

### Mirrored options chain

Press `c` to open the chain. Read calls on the left and puts on the right against the same strike. The bright strike marks ATM and an asterisk marks max pain. Volume and open interest use separate color scales across both sides of each expiry. Stronger shading indicates a higher concentration. On narrow screens, zoom a leg or select a strike to see more detail.

<img src="docs/images/mirrored-chain.png" alt="Calls and puts mirrored around one strike column, with a vertical ticker sidebar" width="100%" />

### Sidebar and themes

Press `l` to switch between the horizontal watchlist and a scrollable sidebar. Press `y` to choose Midnight, Bloomberg Amber, Monochrome or High Contrast. Use the arrow keys and Enter to apply a theme or Esc to cancel. TapeWatch remembers the theme, layout, ticker focus, tape and chain zoom, strike range, active filters and saved scanners across launches.

<img src="previews/workspace.png" alt="Restored Amber workspace with SPY selected, the sidebar, options zoom and a 0DTE scanner" width="100%" />

### Interactive Watchlist & Built-In Order-Flow Legend

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/images/add-ticker-modal.png" alt="Add Tickers modal with live validation" width="100%" />
      <p align="center"><sub><b>Press <code>a</code></b> — Add one or more symbols (comma or space separated), verified live before saving to <code>~/.config/tapewatch/watchlist.json</code>.</sub></p>
    </td>
    <td width="50%" valign="top">
      <img src="previews/shortcuts.png" alt="Order-Flow Legend and Keyboard Shortcuts modal" width="100%" />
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
| `l` / `y` | Toggle the watchlist sidebar / select a theme |
| `f` / `w` | Cycle all, bullish, bearish, unusual and whale filters / toggle whales only |
| `u` | Inspect quote and options poll ages, missed updates and missing expiries |
| `h` | Hot Contracts. Use `1`, `2`, `3` to rank by 1, 5 or 15 minutes |
| `b` | Smart Alerts. Press `Space` here to toggle desktop delivery for this session |
| `b` → `e` | Edit the watchlist rule or a ticker override. Press `Ctrl+S` to save |
| `b` → `z` | Replay the selected alert. Press `r` to start up to 60 seconds earlier or `a` to return |
| `g` | Estimated gamma exposure. Use `,` and `.` to step through expirations |
| `v` / `k` | Intraday flow and five-minute relative volume / premium by strike and expiry |
| `i` | Combine tape filters. `Enter` applies a numeric edit and `Ctrl+R` resets all filters |
| `j` | Load a saved scanner with `Enter` or name the current filters with `Ctrl+N` |
| `z` | Replay a recording. Use `1`, `2`, `3` for 1×, 5× or 20× |
| `c` | Switch between the tapes and the options chain |
| `s` / `o` | Zoom shares or options on the tapes, calls or puts in the chain |
| `Space` / `Enter` | Toggle the current expiry / toggle a highlighted expiry banner |
| `Enter` on a strike | Inspect the focused call or put. `Tab` switches legs when both exist |
| `Esc` | Return to the previous screen |
| `+` / `-` / `n` | Expand all, collapse all or isolate one expiry |
| `,` / `.` / `m` | Step between expiries or cycle the strike window |
| `t` / `e` | Jump to the newest or oldest rows |
| `p` | **Pause / Resume** scrolling (buffers incoming live prints while paused) |
| `r` | Force an immediate quotes & options chain refresh |
| `?` | Open the Order-Flow Legend & Shortcuts overlay |
| `q` | Clean graceful shutdown (closes WebSockets & flushes SQLite WAL) |

---

## Reading the scanner

<img src="previews/hot-live.png" alt="Hot Contracts ranked over five minutes, with illustrative activity and source labels" width="100%" />

*Simulated data. The selected row shows totals for all three windows along the bottom.*

### Check feed health

The status line covers the whole watchlist. Press `u` or click the line for the per-ticker breakdown. Ages measure time since the last successful REST poll. A successful response with no trades keeps the channel healthy. The watchlist shows the oldest successful poll and the worst state for each channel. Quote and options failures are tracked independently.

- `WAIT` means the first poll has yet to finish. `MISSED` means the latest poll failed. `STALE` means there has been no success for more than three polling intervals, with a 15-second minimum.
- `PARTIAL` means some requested expiries are missing or a provider returned a limited page. Coverage counts distinct ticker and expiry pairs. A dash means the count is unavailable. A trailing `+ ?` marks unknown coverage for part of the watchlist. Misses count failed or partial polls per ticker and channel in the current trading session.
- Yahoo normally checks the first four expirations, or up to six during startup and reconciliation. Hot Contracts reports health for the current scope. Volume recovered after an interruption, stale interval or correction appears as `HIST`. Only subsequent consecutive readings count toward acceleration or alerts.
- If Yahoo returns an empty daily chart before the first trade, TapeWatch can show the most recent session's dated `HIST` minute bars. Those bars stay out of today's VWAP and flow.
- Yahoo `--health` samples up to eight quote symbols and the first two option chains. A missing symbol or requested expiry causes the check to fail.

![Feed Health with partial, missed and stale polls](previews/feed-health.png)

### Save a scanner and connect it to alerts

1. Press `i`, set maximum DTE to `0`, choose a minimum premium and signal, then apply.
2. Press `j`, name the current filters **0DTE Momentum** and press `Enter`. In a populated library, `Ctrl+N` focuses the name field. To recall a preset, highlight it and press `Enter`.
3. Press `b` then `e`, choose the watchlist default or an individual ticker, select the scanner and save. A linked rule monitors matching options only. Other rules continue unchanged. Switching tape filters leaves alert rules in place.
4. Highlight an alert and press `z`. Replay opens paused at the triggering event for that ticker and Eastern session. Press `r` to play the lead-in, `a` to jump back or `Esc` to return to alerts.

![Named scanners with their saved conditions](previews/scanners.png)

A ticker override replaces the full default rule. **Inherit** removes that override. **Reset** on the watchlist restores the factory thresholds. A zero dollar or repeat threshold disables that trigger. A zero cooldown allows every qualifying event. Changed rules start with a fresh detection window for the affected tickers. To remove a scanner, unlink it from any rules, then press **Delete** twice. The current tape filters stay in place.

![Ticker-specific alert rule linked to 0DTE Momentum](previews/rules-saved.png)

TapeWatch saves the workspace, library and rules atomically in `~/.config/tapewatch/preferences.json`. A custom watchlist filename such as `desk.json` uses `desk.json.preferences.json` alongside it. Provider credentials stay out of this file. TapeWatch preserves unreadable or newer files and warns before using session defaults. Desktop delivery, pause, open dialogs and replay position are session-only.

### Where the activity comes from

| Kind | What one row represents |
| :--- | :--- |
| `EXEC` | An individual trade reported with price, size and time. Only these rows qualify for whale, block and sweep tags. |
| `EST` | An estimated update. Yahoo options use the increase in cumulative volume multiplied by the latest price and 100. The increase can include many trades. |
| `HIST` | Historical context such as a one-minute bar, a first options snapshot or volume recovered after a gap. Timing and direction are approximate. |
| `UNK` | An older cached record with insufficient source information. |

Yahoo share updates can reflect a volume delta or an extended-hours quote change. Polygon options snapshots without a complete last trade use aggregate volume. The daily `EST` bar counts updates and estimates dollars across the covered expirations. Quote-side signals always infer direction.

### Find a contract

- **Hot Contracts** uses `EXEC` and `EST` only. It compares the selected interval with the equal-length interval immediately before it. The score gives equal weight to premium, positive change in dollars per minute and positive change in contracts per minute. Each component is divided by its largest value in the filtered list. `Qty` sums incremental sizes. A mixed-source group shows `EST`. Press `t` to switch between now and the last recorded observation in scope.
- **Smart Alerts** monitors the entire watchlist independently of display filters. The log holds 250 alerts. By default, a whale requires at least $1M in shares or $250K in option premium. A repeat requires three executions or rising volume updates in the same contract over five minutes. A reversal requires the five-minute options imbalance to change direction, with at least $50K of directional premium and a 20% imbalance on each side of the change. The default cooldown is five minutes per alert type and contract or ticker. Custom thresholds apply to alerts only. Tape tags keep the standard thresholds. Desktop delivery is off at startup and uses macOS notifications or Linux `notify-send` when enabled. The operating system may require notification permission.
- **Filters** combine minimum premium, inclusive DTE range, moneyness, minimum daily volume divided by open interest and the shared tape signal. ATM covers strikes within 1.5% of the observed underlying price. Missing spot cannot satisfy moneyness, and zero OI cannot satisfy a positive ratio threshold. Option limits apply to the options tape, rankings, chart premium and heatmap. Watchlist totals and the daily bar stay unfiltered.
- **Contract history** opens from a strike, Hot Contracts or a contract-specific alert. It includes all retained rows for that exact ticker and contract, including rows outside the in-memory tape. Use `r` to refresh or `,` and `.` to page through longer histories.

### Charts and replay

Use `[` and `]` in charts to change ticker and `r` to refresh. Index symbols identify their ETF proxy. The flow chart aligns price, volume-weighted price and cumulative bullish and bearish options premium on a single ET timeline. It uses captured rows and carries the latest value across gaps. Each line has its own vertical scale. The heatmap sums captured calls and puts at each strike and expiry. The displayed date identifies the session being shown.

**Relative volume** compares the last completed five-minute interval between 09:30 and 16:00 ET with the same clock interval on recorded weekdays in the preceding seven calendar days. The chart shows current volume, the mean and the number of matching sessions for shares and options separately. It uses unfiltered local captures. A minute bar supersedes overlapping share updates, and only incremental `EXEC` or `EST` option sizes count. Each interval needs data in all five minutes. Missing history produces a dash. Partial market coverage and sparse recordings can affect the comparison.

![Shares and contracts compared with the same interval on four prior days](previews/rvol.png)

**Gamma exposure** covers one expiration at a time. The model assumes positive calls and negative puts. Per-leg dollar exposure for a 1% spot move is `gamma × open interest × 100 × spot² × 0.01` before applying the sign. The three largest gross concentrations use absolute exposure. These are estimates because dealer positions are unknown. See the [OptionCharts explanation of the convention](https://optioncharts.io/docs/gamma-exposure).

The flip is the nearest modeled sign change within ±20% of spot. TapeWatch reprices the covered legs using Black–Scholes with fixed IV and OI, a 4.5% rate and a minimum 0.15 day to expiry. Partial results show OI coverage. A missing leg or unavailable gamma appears as a dash. If a leg included at spot lacks IV, the flip is unavailable.

**Replay** uses the selected ticker or watchlist. Press `Space` to pause or restart a finished session, `←` / `→` to step between event times, `Home` / `End` to seek, and `,` / `.` to change dates. The local SQLite store keeps a rolling seven days, pruned at startup. Removing a ticker also removes its recordings. Replay reads the captured timeline without writing rows or generating alerts. Live capture and monitoring continue separately.

![Alert replay paused on the triggering option execution](previews/alert-replay.png)

[Browse all TUI previews](previews/README.md)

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
├── styles.tcss          # Tape, chain, watchlist and modal layouts
├── themes.py            # Shared Textual and Rich color palettes
├── chain_view.py        # Mirrored columns, expiry banners and volume/OI heatmaps
├── feed.py              # Poll results, continuity and per-symbol health
├── feed_view.py         # Watchlist status line and per-symbol drilldown
├── preferences.py       # Versioned workspace, saved scanners and alert rules
├── settings_views.py    # Scanner library and rule editor
├── relative.py          # Same-time historical volume comparisons
├── scanner.py           # Rolling contract rankings, filters, flow series and strike totals
├── scanner_views.py     # Hot Contracts, Smart Alerts and contract drilldown
├── alerts.py            # Rolling detection, cooldowns and local desktop delivery
├── filters.py           # Filter editor
├── charts.py            # Flow, strike heatmap and gamma screens
├── gamma.py             # Per-strike exposure and fixed-IV flip calculation
├── replay.py            # Read-only playback clock
├── replay_view.py       # Session selection, playback controls and paged tape
├── classifier.py        # Lee-Ready equities + Options Quote Rule bullish/bearish engine
├── models.py            # Strict Pydantic v2 domain models & flow rollup scoring
├── config.py            # pydantic-settings, symbol validation, index proxies, atomic watchlist store
├── storage.py           # SQLite WAL recordings (~/.local/share/tapewatch/tape.db)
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
