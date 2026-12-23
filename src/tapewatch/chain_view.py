"""Mirrored, width-aware presentation of one options chain expiration."""

from __future__ import annotations

from functools import lru_cache
from math import sqrt

from rich.text import Text
from textual.color import Color

from tapewatch.classifier import format_count, format_dollars
from tapewatch.models import OptionChainLeg, OptionChainSnapshot
from tapewatch.themes import palette


def leg_columns(width: int) -> dict[str, int]:
    """From the strike outwards. Keep the two heat columns even in compact mode."""
    sizes = {
        "Last": 7,
        "Bid": 7,
        "Ask": 7,
        "Vol": 6,
        "OI": 6,
        "Prem": 8,
        "@Ask": 6,
        "@Bid": 6,
        "IV": 5,
        "Δ": 6,
    }
    # Always remove paired metrics together. The inspector still has the details.
    for group in (("Δ",), ("IV",), ("@Ask", "@Bid"), ("Prem",), ("Ask", "Bid"), ("Last",)):
        if sum(sizes.values()) <= width:
            break
        for name in group:
            del sizes[name]
    for i in range(width - sum(sizes.values())):
        sizes[list(sizes)[i % len(sizes)]] += 1
    return sizes


def heat_limits(chain: OptionChainSnapshot) -> tuple[int, int]:
    """Use the entire expiry so widening the strike window doesn't recolor existing rows."""
    vol = oi = 0
    for row in chain.rows:
        for leg in (row.call, row.put):
            if leg:
                vol = max(vol, leg.volume)
                oi = max(oi, leg.open_interest)
    return vol, oi


@lru_cache(maxsize=128)
def _shade(base: str, tint: str, level: int) -> str:
    return Color.parse(base).blend(Color.parse(tint), level * 0.04).hex


def heat_style(value: float, peak: float, tint: str) -> str:
    if value <= 0 or peak <= 0:
        return ""
    level = max(1, round(8 * sqrt(value / peak)))
    return " on " + _shade(palette().surface, tint, level)


def _count(value: int) -> str:
    if 10000 <= value < 1000000:
        return f"{value / 1000:.0f}K"
    return format_count(value)


def _premium(value: float) -> str:
    if 10000 <= value < 1000000:
        return f"${value / 1000:.0f}K"
    if 10000000 <= value < 1000000000:
        return f"${value / 1000000:.0f}M"
    return format_dollars(value)


def _px(value: float | None) -> str:
    return f"{value:.2f}" if value and value > 0 else "–"


def _iv(value: float | None) -> str:
    return f"{value * 100:.0f}%" if value and 0.001 < value <= 10 else "–"


def _cells(
    columns: dict[str, int], data: dict[str, tuple[str, str]], background: str = ""
) -> tuple[Text, ...]:
    result = []
    dim = palette().dim
    for name, width in columns.items():
        value, style = data.get(name, ("", dim))
        result.append(
            Text(
                value.rjust(width - 1) + " ",
                style=background + style,
                no_wrap=True,
                overflow="ellipsis",
            )
        )
    return tuple(result)


def banner_cells(
    columns: dict[str, int],
    chain: OptionChainSnapshot | None,
    *,
    is_call: bool,
    ask_bid: tuple[int, int],
    dte: int,
    expanded: bool,
    loading: bool,
) -> tuple[Text, ...]:
    p = palette()
    bg = p.panel if expanded else p.stripe
    tint = p.accent if is_call else p.put
    data = {"Last": (f"{dte}D", f"bold {p.text}")}
    if chain:
        ask, bid = ask_bid
        vol = chain.total_call_vol if is_call else chain.total_put_vol
        oi = chain.total_call_oi if is_call else chain.total_put_oi
        prem = chain.total_call_prem if is_call else chain.total_put_prem
        data.update(
            {
                "Vol": (_count(vol), f"bold {tint}"),
                "OI": (_count(oi), f"bold {tint}"),
                "Prem": (_premium(prem), f"bold {p.ink}"),
                "@Ask": (_count(ask), p.up if is_call else p.down),
                "@Bid": (_count(bid), p.down if is_call else p.up),
                "IV": (_iv(chain.atm_iv), p.muted),
            }
        )
        if chain.expected_move_pct is not None:
            data["Bid"] = (f"±{chain.expected_move_pct:.1f}%", p.muted)
        if chain.max_pain is not None:
            data["Ask"] = (f"{chain.max_pain:g}*", p.muted)
    if loading:
        data["Bid"] = ("LOAD", p.accent)
    return _cells(columns, data, f"on {bg} ")


def leg_cells(
    columns: dict[str, int],
    leg: OptionChainLeg | None,
    *,
    ask_bid: tuple[int, int],
    wall: bool,
    limits: tuple[int, int],
) -> tuple[Text, ...]:
    p = palette()
    if not leg:
        return _cells(columns, dict.fromkeys(columns, ("–", p.dim)))
    call = leg.contract_type == "CALL"
    tint = p.accent if call else p.put
    ask, bid = ask_bid
    delta = (
        "–" if leg.delta is None else f"{leg.delta:+.2f}".replace("+0.", ".").replace("-0.", "-.")
    )
    bg = f" on {p.panel}" if leg.in_the_money else ""
    vol_style = f"bold {p.hot}" if leg.is_unusual else p.ink
    oi_style = f"bold {p.ink}" if wall else p.text
    return _cells(
        columns,
        {
            "Last": (_px(leg.last), (f"bold {p.ink}" if leg.volume else p.muted) + bg),
            "Bid": (_px(leg.bid), p.text + bg),
            "Ask": (_px(leg.ask), p.text + bg),
            "Vol": (_count(leg.volume), vol_style + heat_style(leg.volume, limits[0], tint)),
            "OI": (
                _count(leg.open_interest),
                oi_style + heat_style(leg.open_interest, limits[1], tint),
            ),
            "Prem": (
                _premium(leg.day_premium) if leg.volume else "–",
                f"bold {p.text}" if leg.day_premium >= 250_000 else p.muted,
            ),
            "@Ask": (_count(ask) if ask else "–", (p.up if call else p.down) if ask else p.dim),
            "@Bid": (_count(bid) if bid else "–", (p.down if call else p.up) if bid else p.dim),
            "IV": (_iv(leg.implied_volatility), p.muted),
            "Δ": (delta, tint),
        },
    )


def strike_cell(strike: float, *, atm: bool, max_pain: bool) -> Text:
    p = palette()
    value = f"{strike:.3f}".rstrip("0").rstrip(".") + ("*" if max_pain else "")
    if atm:
        return Text(value.center(10), style=f"bold {p.surface} on {p.accent}")
    return Text(value.center(10), style=f"bold {p.ink}")
