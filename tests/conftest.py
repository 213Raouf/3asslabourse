from __future__ import annotations

from datetime import datetime, time, timedelta
from pathlib import Path

import pytest

from catalyst.config import AppConfig, load_config
from catalyst.models import MarketData, NewsItem
from catalyst.timeutil import ET, UTC, et_date, session_open_dt

REPO = Path(__file__).resolve().parents[1]
GOLDEN = REPO / "tests" / "fixtures" / "golden"

# Mercredi 10 juin 2026, 10 h 30 HE (séance ouverte)
NOW = datetime(2026, 6, 10, 14, 30, tzinfo=UTC)
PUB = datetime(2026, 6, 10, 14, 0, tzinfo=UTC)  # 10 h 00 HE
PRIORITY = ["TSX", "TSXV", "NASDAQ", "NYSE", "NYSE_AMERICAN", "CSE", "CBOE_CA", "OTC"]


@pytest.fixture
def cfg() -> AppConfig:
    """Réglages réels, sans le tri de qualité : ces tests vérifient chaque message. Le tri a les siens (test_quality.py)."""
    c = load_config(REPO / "config")
    c.settings.quality.enabled = False
    return c


def news(title: str, body: str = "", *, source: str = "test", published: datetime | None = PUB, **kw) -> NewsItem:
    return NewsItem(source=source, title=title, body=body, t_published=published, t_seen=kw.pop("t_seen", NOW), **kw)


def previous_sessions(day, n: int):  # noqa: ANN001, ANN201
    days, cur = [], day - timedelta(days=1)
    while len(days) < n:
        if cur.weekday() < 5:
            days.append(cur)
        cur -= timedelta(days=1)
    return list(reversed(days))


def make_market_data(
    symbol: str = "ABX.TO",
    *,
    now: datetime = NOW,
    base: float = 10.0,
    daily_range: float = 0.4,
    daily_volume: float = 200_000,
    sessions: int = 60,
    intraday_sessions: int = 4,
    minute_volume: float = 500.0,
    today_minute_volume: float | None = None,
    pub_time: datetime | None = None,
    post_price: float | None = None,
    market_cap: float | None = 400e6,
    revenue: float | None = 310e6,
    currency: str = "CAD",
    long_name: str | None = "Acier Boreal Inc.",
    sector: str | None = "Industrials",
    delay: int = 15,
) -> MarketData:
    """Données synthétiques : séances plates (ATR = daily_range), puis éventuellement un saut après `pub_time`."""
    today = et_date(now)
    days = previous_sessions(today, sessions)
    daily = [
        (datetime.combine(d, time(0, 0), tzinfo=ET).astimezone(UTC), base, base + daily_range / 2, base - daily_range / 2, base, daily_volume)
        for d in days
    ]
    intraday = []
    for d in days[len(days) - intraday_sessions :]:
        opened = session_open_dt(d)
        for m in range(390):
            intraday.append((opened + timedelta(minutes=m), base, base, base, base, minute_volume))
    effective_now = now - timedelta(minutes=delay)
    opened = session_open_dt(today)
    volume = minute_volume if today_minute_volume is None else today_minute_volume
    m = 0
    while opened + timedelta(minutes=m + 1) <= effective_now:
        t = opened + timedelta(minutes=m)
        price = post_price if (post_price is not None and pub_time is not None and t >= pub_time) else base
        intraday.append((t, price, price, price, price, volume))
        m += 1
    last = intraday[-1][4] if intraday else base
    return MarketData(
        symbol=symbol,
        provider="static",
        fetched_at=now,
        quote_currency=currency,
        financial_currency=currency,
        last_price=last,
        prev_close=base,
        quote_time=(intraday[-1][0] + timedelta(minutes=1)) if intraday else None,
        market_cap=market_cap,
        revenue_ttm=revenue,
        sector=sector,
        long_name=long_name,
        daily=daily,
        intraday=intraday,
        delay_minutes=delay,
    )
