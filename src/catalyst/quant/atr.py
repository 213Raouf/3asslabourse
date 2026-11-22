"""ATR (Average True Range) de Wilder — mesure de la volatilité « normale » du titre."""

from __future__ import annotations

from catalyst.models import Bar


def true_ranges(bars: list[Bar]) -> list[float]:
    return [max(b.h - b.l, abs(b.h - prev.c), abs(b.l - prev.c)) for prev, b in zip(bars, bars[1:])]


def wilder_atr(bars: list[Bar], period: int = 14) -> float | None:
    """ATR lissé de Wilder. Nécessite au moins period + 1 barres."""
    if period <= 0 or len(bars) < period + 1:
        return None
    trs = true_ranges(bars)
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr
