"""Fuseaux horaires et séances de bourse (TSX / TSXV / NYSE / NASDAQ : 9 h 30 – 16 h, heure de l'Est)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/Toronto")
UTC = timezone.utc
SESSION_OPEN = time(9, 30)
SESSION_CLOSE = time(16, 0)
SESSION_MINUTES = 390.0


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


def session_close_dt(d: date) -> datetime:
    return datetime.combine(d, SESSION_CLOSE, tzinfo=ET).astimezone(UTC)


def is_weekday(d: date) -> bool:
    return d.weekday() < 5


def session_state(now: datetime) -> tuple[str, float | None]:
    """Renvoie (état, minutes depuis l'ouverture). États : PRE, OPEN, POST, CLOSED.

    Les jours fériés ne sont pas gérés (MVP) : un férié apparaît comme une séance sans transactions.
    """
    now_et = ensure_utc(now).astimezone(ET)
    if not is_weekday(now_et.date()):
        return "CLOSED", None
    t = now_et.time()
    if t < SESSION_OPEN:
        return "PRE", None
    if t >= SESSION_CLOSE:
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
