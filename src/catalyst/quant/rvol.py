"""Volume relatif (RVOL) comparé au volume HABITUEL À LA MÊME HEURE.

Méthode 1 (préférée) : profil propre au titre, à partir des barres 1 min des séances précédentes.
Méthode 2 (repli)    : ADV20 × fraction cumulée attendue (courbe en U par défaut, signalée RVOL_DEFAULT_CURVE).
Hors séance, en halt ou trop tôt après l'ouverture : RVOL = N/A (jamais calculé de force).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta

from catalyst.models import Bar
from catalyst.timeutil import et_date, minutes_since_open, session_state

# (minutes depuis l'ouverture, fraction cumulée du volume quotidien) — profil typique en « U »
DEFAULT_CURVE: list[tuple[float, float]] = [
    (0, 0.0), (30, 0.13), (60, 0.22), (90, 0.29), (150, 0.40), (210, 0.49),
    (270, 0.58), (330, 0.71), (360, 0.80), (390, 1.0),
]  # fmt: skip


def expected_fraction(minutes: float, curve: list[tuple[float, float]] = DEFAULT_CURVE) -> float:
    if minutes <= curve[0][0]:
        return curve[0][1]
    for (m0, f0), (m1, f1) in zip(curve, curve[1:]):
        if minutes <= m1:
            return f0 + (f1 - f0) * (minutes - m0) / (m1 - m0)
    return curve[-1][1]


def compute_rvol(
    intraday: list[Bar],
    now: datetime,
    adv20_shares: float | None,
    *,
    delay_minutes: int = 0,
    min_minutes: float = 5,
    min_sessions: int = 3,
    market: str | None = None,
) -> tuple[float | None, str | None]:
    # Avec des cotations retardées, le volume connu s'arrête à « now - délai »
    effective_now = now - timedelta(minutes=delay_minutes)
    state, minutes = session_state(effective_now, market)
    if state != "OPEN" or minutes is None or minutes < min_minutes:
        return None, None
    today = et_date(effective_now)
    today_volume = sum(b.v for b in intraday if et_date(b.t) == today and b.t <= effective_now)

    per_session: dict = defaultdict(float)
    session_totals: dict = defaultdict(float)
    for b in intraday:
        d = et_date(b.t)
        if d >= today:
            continue
        session_totals[d] += b.v
        if minutes_since_open(b.t) < minutes:
            per_session[d] += b.v
    cumulative = [per_session[d] for d, total in session_totals.items() if total > 0]
    if len(cumulative) >= min_sessions:
        expected = sum(cumulative) / len(cumulative)
        if expected > 0:
            return today_volume / expected, f"PROFILE_{len(cumulative)}D"
    if adv20_shares and adv20_shares > 0:
        expected = adv20_shares * expected_fraction(minutes)
        if expected > 0:
            return today_volume / expected, "DEFAULT_CURVE"
    return None, None


EXT_PRE_START = -330.0  # 4 h 00 HE, en minutes depuis l'ouverture de 9 h 30
EXT_POST_START = 391.0  # 16 h 01 HE (la barre de 16 h 00 contient l'enchère de clôture, pas l'après-marché)
EXT_POST_END = 630.0  # 20 h 00 HE


def extended_window(state: str, now: datetime) -> tuple[float, float] | None:
    """Fenêtre pré/post-marché écoulée aujourd'hui, en minutes depuis l'ouverture : (début, maintenant)."""
    m = minutes_since_open(now)
    if state == "PRE" and m > EXT_PRE_START:
        return EXT_PRE_START, m
    if state == "POST" and m > EXT_POST_START:
        return EXT_POST_START, min(m, EXT_POST_END)
    return None


def compute_extended(
    intraday: list[Bar], now: datetime, state: str, *, min_sessions: int = 3
) -> tuple[float | None, float | None, float | None, float]:
    """Hors séance : (dernier prix, volume du jour, RVOL vs même fenêtre des séances précédentes, $ échangés)."""
    window = extended_window(state, now)
    if window is None:
        return None, None, None, 0.0
    start, end = window
    today = et_date(now)
    today_bars = [b for b in intraday if et_date(b.t) == today and start <= minutes_since_open(b.t) < end and b.t <= now]
    if not today_bars:
        return None, None, None, 0.0
    price = today_bars[-1].c
    volume = sum(b.v for b in today_bars)
    dollars = sum(b.v * b.c for b in today_bars)
    per_session: dict = defaultdict(float)
    for b in intraday:
        d = et_date(b.t)
        if d < today and start <= minutes_since_open(b.t) < end:
            per_session[d] += b.v
    history = [v for v in per_session.values() if v > 0]
    rvol = None
    if len(history) >= min_sessions:
        expected = sum(history) / len(history)
        rvol = volume / expected if expected > 0 else None
    return price, volume, rvol, dollars
