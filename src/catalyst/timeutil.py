"""Fuseaux horaires et séances de bourse (TSX / TSXV / NYSE / NASDAQ : 9 h 30 – 16 h, heure de l'Est).

Jours fériés et séances écourtées : les marchés US et canadiens n'ont PAS le même calendrier (le 26/11/2026,
Thanksgiving US, Wall Street était fermée mais Toronto ouverte ; le 27/11, Wall Street fermait à 13 h).
Les fonctions acceptent `market` (« US » ou « CA ») ; sans marché, seul le week-end est exclu (ancien comportement).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/Toronto")
UTC = timezone.utc
SESSION_OPEN = time(9, 30)
SESSION_CLOSE = time(16, 0)
SESSION_MINUTES = 390.0

# À METTRE À JOUR chaque année (calendriers officiels NYSE et TSX).
HOLIDAYS: dict[str, frozenset[date]] = {
    "US": frozenset({
        date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19),
        date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25),
        date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26), date(2027, 5, 31), date(2027, 6, 18),
        date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25), date(2027, 12, 24),
    }),
    "CA": frozenset({
        date(2026, 1, 1), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 18), date(2026, 7, 1), date(2026, 8, 3),
        date(2026, 9, 7), date(2026, 10, 12), date(2026, 12, 25), date(2026, 12, 28),
        date(2027, 1, 1), date(2027, 2, 15), date(2027, 3, 26), date(2027, 5, 24), date(2027, 7, 1), date(2027, 8, 2),
        date(2027, 9, 6), date(2027, 10, 11), date(2027, 12, 27), date(2027, 12, 28),
    }),
}  # fmt: skip
EARLY_CLOSE: dict[str, dict[date, time]] = {
    "US": {date(2026, 11, 27): time(13, 0), date(2026, 12, 24): time(13, 0), date(2027, 11, 26): time(13, 0)},
    "CA": {date(2026, 12, 24): time(13, 0), date(2027, 12, 24): time(13, 0)},
}
HOLIDAY_NAMES: dict[date, str] = {
    date(2026, 11, 26): "Thanksgiving (US)", date(2026, 12, 25): "Noël", date(2026, 12, 28): "Boxing Day (Canada)",
    date(2027, 1, 1): "Jour de l'an", date(2026, 10, 12): "Action de grâce (Canada)", date(2027, 11, 25): "Thanksgiving (US)",
}  # fmt: skip
_CA_SUFFIXES = (".TO", ".V", ".CN", ".NE")


def market_of(yahoo_symbol: str | None) -> str:
    """« CA » pour une cotation Yahoo canadienne (.TO, .V, .CN, .NE), sinon « US »."""
    return "CA" if yahoo_symbol and yahoo_symbol.upper().endswith(_CA_SUFFIXES) else "US"


def is_trading_day(d: date, market: str | None = None) -> bool:
    if d.weekday() >= 5:
        return False
    return market is None or d not in HOLIDAYS.get(market, frozenset())


def close_time(d: date, market: str | None = None) -> time:
    if market is None:
        return SESSION_CLOSE
    return EARLY_CLOSE.get(market, {}).get(d, SESSION_CLOSE)


def market_calendar_note(d: date) -> str | None:
    """Phrase pour le bilan quand un des deux marchés est fermé ou écourté ce jour-là (sinon None)."""
    notes = []
    for market, label in (("US", "Wall Street"), ("CA", "Toronto")):
        if d.weekday() >= 5:
            return None
        if d in HOLIDAYS.get(market, frozenset()):
            name = HOLIDAY_NAMES.get(d)
            notes.append(f"{label} fermée" + (f" ({name})" if name else " (jour férié)"))
        elif (t := EARLY_CLOSE.get(market, {}).get(d)) is not None:
            notes.append(f"{label} ferme à {t.hour} h")
    return " · ".join(notes) or None


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def iso(dt: datetime | None) -> str | None:
    dt = ensure_utc(dt)
    return dt.isoformat() if dt else None


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return ensure_utc(datetime.fromisoformat(value))


def et_date(dt: datetime) -> date:
    return ensure_utc(dt).astimezone(ET).date()


def session_open_dt(d: date) -> datetime:
    return datetime.combine(d, SESSION_OPEN, tzinfo=ET).astimezone(UTC)


def session_close_dt(d: date, market: str | None = None) -> datetime:
    return datetime.combine(d, close_time(d, market), tzinfo=ET).astimezone(UTC)


def is_weekday(d: date) -> bool:
    return d.weekday() < 5


def session_state(now: datetime, market: str | None = None) -> tuple[str, float | None]:
    """Renvoie (état, minutes depuis l'ouverture). États : PRE, OPEN, POST, CLOSED.

    Avec `market` (« US » / « CA ») : un jour férié de ce marché est CLOSED et une séance écourtée ferme plus tôt.
    """
    now_et = ensure_utc(now).astimezone(ET)
    if not is_trading_day(now_et.date(), market):
        return "CLOSED", None
    t = now_et.time()
    if t < SESSION_OPEN:
        return "PRE", None
    if t >= close_time(now_et.date(), market):
        return "POST", None
    opened = datetime.combine(now_et.date(), SESSION_OPEN, tzinfo=ET)
    return "OPEN", (now_et - opened).total_seconds() / 60.0


def minutes_since_open(dt: datetime) -> float:
    """Minutes écoulées depuis l'ouverture du jour de `dt` (peut être négatif ou > 390)."""
    dt_et = ensure_utc(dt).astimezone(ET)
    opened = datetime.combine(dt_et.date(), SESSION_OPEN, tzinfo=ET)
    return (dt_et - opened).total_seconds() / 60.0


def next_weekday(d: date) -> date:
    d = d + timedelta(days=1)
    while not is_weekday(d):
        d += timedelta(days=1)
    return d
