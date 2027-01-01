"""Tendance du titre avant un événement : sens, vitesse, volume. Décrit le passé récent, ne prédit pas le résultat."""

from __future__ import annotations

from dataclasses import dataclass, field

from catalyst.models import Bar
from catalyst.quant.atr import wilder_atr


@dataclass
class Trend:
    label: str  # HAUSSIÈRE | BAISSIÈRE | INDÉCISE | INCONNUE
    last: float | None = None
    ret_5d: float | None = None
    ret_20d: float | None = None
    vs_sma50: float | None = None
    volume_ratio: float | None = None  # volume moyen 5 séances ÷ 20 précédentes
    daily_move: float | None = None  # ATR 14 j en % du prix : mouvement quotidien normal
    from_high: float | None = None  # écart au plus haut des barres disponibles (≤ 1 an)
    notes: list[str] = field(default_factory=list)


def compute_trend(bars: list[Bar]) -> Trend:
    if len(bars) < 21 or bars[-1].c <= 0:
        return Trend("INCONNUE", last=bars[-1].c if bars else None)
    closes = [b.c for b in bars]
    last = closes[-1]
    sma = lambda n: sum(closes[-n:]) / n if len(closes) >= n else None  # noqa: E731
    sma20, sma50 = sma(20), sma(50)
    atr = wilder_atr(bars)
    t = Trend("INDÉCISE", last=last, ret_5d=last / closes[-6] - 1, ret_20d=last / closes[-21] - 1)
    t.vs_sma50 = last / sma50 - 1 if sma50 else None
    t.daily_move = atr / last if atr else None
    t.from_high = last / max(b.h for b in bars) - 1
    before = [b.v for b in bars[-25:-5]]
    if sum(before) > 0:
        t.volume_ratio = (sum(b.v for b in bars[-5:]) / 5) / (sum(before) / len(before))
    # Trois signes indépendants ; en dessous d'un mouvement quotidien normal, la semaine ne compte pas.
    floor = t.daily_move or 0.0
    signs = [
        (t.ret_5d > floor) - (t.ret_5d < -floor),
        (last > sma20) - (last < sma20),
        ((sma20 > sma50) - (sma20 < sma50)) if sma50 else 0,
    ]
    if sum(signs) >= 2:
        t.label = "HAUSSIÈRE"
    elif sum(signs) <= -2:
        t.label = "BAISSIÈRE"
    if t.ret_20d >= 0.20:
        t.notes.append("déjà en forte hausse avant l'événement : une bonne nouvelle peut être déjà payée (« vendre la nouvelle »)")
    if t.ret_20d <= -0.20:
        t.notes.append("forte baisse avant l'événement : le marché doute, une bonne surprise peut faire rebondir, une mauvaise peut accélérer la chute")
    if t.volume_ratio is not None and t.volume_ratio >= 1.5:
        t.notes.append("volume en hausse : des acheteurs ou des vendeurs se placent déjà")
    return t
