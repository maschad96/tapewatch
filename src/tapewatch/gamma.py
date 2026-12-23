"""Estimated dollar gamma per 1% spot move. Calls positive, puts negative by convention."""

from __future__ import annotations

import math
from dataclasses import dataclass

from tapewatch.models import OptionChainSnapshot


@dataclass(frozen=True)
class StrikeExposure:
    strike: float
    calls: float | None
    puts: float | None

    @property
    def net(self) -> float:
        return (self.calls or 0) + (self.puts or 0)

    @property
    def gross(self) -> float:
        return (self.calls or 0) - (self.puts or 0)


@dataclass(frozen=True)
class GammaReport:
    strikes: list[StrikeExposure]
    flip: float | None
    included: int
    total: int
    modeled: int
    covered_oi: int
    total_oi: int

    @property
    def net(self) -> float:
        return sum(r.net for r in self.strikes)

    @property
    def concentrations(self) -> list[StrikeExposure]:
        levels = sorted(self.strikes, key=lambda r: r.gross, reverse=True)
        return [r for r in levels[:3] if r.gross > 0]


@dataclass(frozen=True)
class _Model:
    """Precomputed coefficients for fixed-IV Black-Scholes gamma repricing."""

    shift: float
    scale: float
    weight: float

    def exposure(self, spot: float) -> float:
        d1 = (math.log(spot) + self.shift) / self.scale
        return self.weight * spot * math.exp(-0.5 * d1 * d1)


def _nearest_flip(spot: float, models: list[_Model]) -> float | None:
    """Find the nearest bracketed sign change in ±20%, then bisect the spot interval."""
    if not models:
        return None

    def net(price: float) -> float:
        return math.fsum(model.exposure(price) for model in models)

    roots: list[float] = []
    previous = value = 0.0
    for step in range(-100, 101):
        price = spot * (1 + step / 500)
        total = net(price)
        if abs(total) < 0.01:
            # A flat or underflowing tail alone does not establish a crossing.
            continue
        if value and (value > 0) != (total > 0):
            left, right = previous, price
            for _ in range(35):
                mid = (left + right) / 2
                middle = net(mid)
                if middle == 0:
                    left = right = mid
                    break
                if (middle > 0) == (value > 0):
                    left = mid
                else:
                    right = mid
            roots.append((left + right) / 2)
        previous, value = price, total
    return min(roots, key=lambda r: abs(r - spot), default=None)


def gamma_report(chain: OptionChainSnapshot) -> GammaReport:
    spot = chain.spot_price
    models: list[_Model] = []
    rows: list[StrikeExposure] = []
    included = total = covered_oi = total_oi = 0
    years = max(chain.dte, 0.15) / 365
    for row in chain.rows:
        amounts: list[float | None] = [None, None]
        for i, leg in enumerate((row.call, row.put)):
            if leg is None:
                continue
            if leg.open_interest <= 0:
                amounts[i] = 0.0
                continue
            total += 1
            total_oi += leg.open_interest
            if spot <= 0 or leg.strike <= 0 or not math.isfinite(spot):
                continue
            signed_oi = leg.open_interest if i == 0 else -leg.open_interest
            iv = leg.implied_volatility
            model = None
            if iv is not None and 0.001 < iv <= 10.0:
                scale = iv * math.sqrt(years)
                model = _Model(
                    (0.045 + iv**2 / 2) * years - math.log(leg.strike),
                    scale,
                    signed_oi / (scale * math.sqrt(2 * math.pi)),
                )
                models.append(model)
            if leg.gamma is not None and math.isfinite(leg.gamma) and leg.gamma >= 0:
                amounts[i] = leg.gamma * signed_oi * 100 * spot**2 * 0.01
            elif model:
                amounts[i] = model.exposure(spot)
            else:
                continue
            included += 1
            covered_oi += leg.open_interest
        rows.append(StrikeExposure(row.strike, *amounts))
    # The flip must use the same covered set as net GEX. A leg with a supplied
    # gamma but no IV can contribute at spot, but cannot be repriced.
    flip = _nearest_flip(spot, models) if len(models) == included else None
    return GammaReport(rows, flip, included, total, len(models), covered_oi, total_oi)
