"""Radar d'événements à venir : enregistre, alerte à la découverte, rappelle à J-7 et J-1, agenda du dimanche soir.

Trois sources : tous les communiqués lus par le bot, les dépôts SEC des titres de la liste de suivi, et les événements
saisis à la main dans config/events.yaml (réunion locale, date lue dans un journal…).
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from urllib.parse import urljoin

import httpx

from catalyst.config import AppConfig
from catalyst.events.extract import MAJOR_KINDS, EventKind, extract_events
from catalyst.extract.deterministic import choose_listing, find_listing_groups
from catalyst.ingest.edgar import EdgarClient
from catalyst.ingest.html import html_to_text
from catalyst.market.base import MarketDataProvider
from catalyst.market.fx import FxRates
from catalyst.models import MarketData, NewsItem
from catalyst.notify.discord import Notifier
from catalyst.notify.events import build_agenda_message, build_event_message
from catalyst.quant.trend import compute_trend
from catalyst.store.db import Database
from catalyst.textutil import fold
from catalyst.timeutil import ET, UTC, et_date, iso

log = logging.getLogger(__name__)

# Nouvelle écartée par les mots-clés, mais dont le titre ou le résumé annonce une date : son texte complet vaut la lecture.
_HINT_RE = re.compile(
    r"special meeting|pdufa|target action date|advisory committee|public hearing|no later than|will vote|to vote on|"
    r"contingent (?:up)?on|assemblee extraordinaire|audience publique|au plus tard"
)
_DOC_LINK_RE = re.compile(r'href="([^"]*/Archives/edgar/data/[^"]+\.html?)"', re.IGNORECASE)
SEC_CHARS = 80_000


def hints_at_event(item: NewsItem) -> bool:
    return bool(_HINT_RE.search(fold(f"{item.title}\n{item.summary}")))


class EventRadar:
    def __init__(
        self, cfg: AppConfig, db: Database, *, provider: MarketDataProvider, fx: FxRates, notifier: Notifier | None,
        http: httpx.AsyncClient, edgar: EdgarClient, clock: Callable[[], datetime],
    ):  # fmt: skip
        self.cfg, self.settings = cfg, cfg.settings.events
        self.db, self.provider, self.fx, self.notifier = db, provider, fx, notifier
        self.http, self.edgar, self.clock = http, edgar, clock
        self.watchlist = {s.upper() for s in cfg.events.watchlist}
        self._last_tick: datetime | None = None
        self._last_sec: datetime | None = None
        self._read_filings: set[str] = set()
        self._retry_at: dict[int, datetime] = {}

    # ------------------------------------------------------------- collecte
    def register(self, item: NewsItem) -> int:
        """Événements à venir d'un communiqué ; renvoie le nombre de nouveautés."""
        groups = find_listing_groups(item.text)
        listing = choose_listing([li for li, _ in groups[0]], self.cfg.settings.listing.exchange_priority) if groups else None
        if listing is None:
            return 0
        published = item.t_published or item.t_seen
        return self._store(listing.yahoo_symbol, item.text, published, title=item.title, url=item.url, source=item.source)

    def _store(self, symbol: str, text: str, published: datetime, *, title: str, url: str | None, source: str) -> int:
        added, today = 0, et_date(self.clock())
        for ev in extract_events(text, et_date(published), self.settings.extract_horizon_days):
            if ev.day < today:
                continue
            added += self.db.insert_event(
                symbol=symbol, day=ev.day.isoformat(), kind=ev.kind.value, by=ev.by, title=title, quote=ev.quote, url=url,
                source=source, major=ev.kind in MAJOR_KINDS, t_seen=self.clock(),
            )  # fmt: skip
        if added:
            log.info("événements à venir : %d pour %s (%s)", added, symbol, title[:80])
        return added

    def load_manual(self) -> int:
        today = et_date(self.clock())
        return sum(
            self.db.insert_event(
                symbol=e.symbol.upper(), day=e.date.isoformat(), kind=e.kind.value, by=e.by, title=e.title, quote=e.details,
                url=e.url, source="config/events.yaml", major=True, t_seen=self.clock(),
            )
            for e in self.cfg.events.events
            if e.date >= today
        )  # fmt: skip

    async def scan_sec(self) -> int:
        """Dépôts 8-K récents des titres suivis (document principal et communiqués joints)."""
        added, since = 0, self.clock() - timedelta(days=self.settings.sec_lookback_days)
        for symbol in sorted(s for s in self.watchlist if "." not in s):
            for filing in await self.edgar.recent_filings(symbol, since, form="8-K", count=40):
                if not filing.url or filing.url in self._read_filings:
                    continue
                try:
                    for doc in await self._filing_documents(filing.url):
                        text = html_to_text(await self._sec_get(doc))[:SEC_CHARS]
                        added += self._store(
                            symbol, text, filing.filed_at or self.clock(), title=f"Dépôt SEC {filing.label()}", url=filing.url, source="SEC EDGAR"
                        )
                except httpx.HTTPError as exc:
                    log.warning("dépôt SEC illisible %s : %r", filing.url, exc)
                    continue
                self._read_filings.add(filing.url)
        return added

    async def _sec_get(self, url: str) -> str:
        await asyncio.sleep(0.15)  # la SEC limite à 10 requêtes par seconde
        resp = await self.http.get(url, headers=self.edgar.headers, follow_redirects=True)
        resp.raise_for_status()
        return resp.text

    async def _filing_documents(self, index_url: str) -> list[str]:
        page = (await self._sec_get(index_url)).replace("/ix?doc=", "")
        links = dict.fromkeys(urljoin(index_url, h) for h in _DOC_LINK_RE.findall(page))
        return [u for u in links if "-index" not in u][:3]

    # ------------------------------------------------------------- envoi
    async def tick(self, force: bool = False) -> int:
        now = self.clock()
        if not self.settings.enabled:
            return 0
        if not force and self._last_tick is not None and now - self._last_tick < timedelta(minutes=self.settings.check_interval_minutes):
            return 0
        self._last_tick = now
        self.load_manual()
        if self.settings.sec_enabled and (self._last_sec is None or now - self._last_sec >= timedelta(hours=self.settings.sec_interval_hours)):
            self._last_sec = now
            await self.scan_sec()
        if self.notifier is None:
            return 0
        sent = await self._send_due(now)
        await self._maybe_agenda(now)
        return sent

    def _stage(self, days_left: int, done: set[str]) -> str | None:
        """Message dû maintenant. Le rappel le plus serré remplace ceux qu'une pause du bot a fait manquer."""
        for d in sorted(self.settings.reminder_days):
            if days_left <= d:
                return None if f"J-{d}" in done else f"J-{d}"
        return "NEW" if not done and days_left <= self.settings.alert_horizon_days else None

    async def _send_due(self, now: datetime) -> int:
        assert self.notifier is not None
        today, channel, sent = et_date(now), self.notifier.channel, 0
        day_start = iso(datetime.combine(today, datetime.min.time(), tzinfo=ET).astimezone(UTC))
        budget = self.settings.max_alerts_per_day - self.db.query(
            "SELECT COUNT(*) n FROM alerts WHERE kind = 'event' AND delivered = 1 AND channel = ? AND t_alert >= ?", (channel, day_start)
        )[0]["n"]  # fmt: skip
        markets: dict[str, MarketData] = {}
        for row in self.db.upcoming_events(today, major_only=True):
            if sent >= budget:
                log.warning("radar d'événements : plafond quotidien atteint, suite demain")
                break
            days_left = (date.fromisoformat(row["day"]) - today).days
            done = self.db.event_stages(row["id"], channel)
            stage = self._stage(days_left, done)
            if stage is None or self._retry_at.get(row["id"], now) > now:
                continue
            symbol = row["symbol"]
            if symbol not in markets:
                try:
                    markets[symbol] = await asyncio.to_thread(self.provider.fetch, symbol)
                except Exception as exc:  # noqa: BLE001 — la date reste utile sans les cours
                    log.warning("tendance de %s indisponible : %r", symbol, exc)
                    markets[symbol] = MarketData(symbol=symbol, provider="none", fetched_at=now)
            md = markets[symbol]
            if not self._tradable(symbol, md, manual=row["source"] == "config/events.yaml"):
                self._retry_at[row["id"]] = now + timedelta(hours=12)
                continue
            trend = compute_trend(md.daily_bars())
            messages = build_event_message(dict(row), days_left, trend, md, reminder=bool(done))
            ok, err = await self.notifier.send(messages)
            self.db.insert_alert(
                score_id=None, news_id=None, kind="event", tier=None, channel=channel, t_alert=now, latency_seconds=None,
                delivered=ok, error=err, payload=messages[0],
            )  # fmt: skip
            if ok:
                self.db.mark_event_stage(row["id"], stage, channel, now)
                sent += 1
        return sent

    def _tradable(self, symbol: str, md: MarketData, manual: bool) -> bool:
        """Hors liste de suivi : ni géant (l'événement ne le fera pas bouger), ni titre impossible à revendre."""
        if manual or symbol in self.watchlist:
            return True
        rate, _ = self.fx.to_usd(md.quote_currency or ("CAD" if "." in symbol else "USD"))
        bars = md.daily_bars()[-20:]
        if not rate or not md.market_cap or not bars:
            return False
        adv = sum(b.v * b.c for b in bars) / len(bars) * rate
        return md.market_cap * rate <= self.settings.max_market_cap_usd and adv >= self.settings.min_dollar_volume_usd

    async def _maybe_agenda(self, now: datetime) -> None:
        """Dimanche dès 18 h HE, ou lundi si le bot était éteint : les 14 prochains jours en un message."""
        assert self.notifier is not None
        local = now.astimezone(ET)
        if not self.settings.weekly_agenda or not (local.weekday() == 0 or (local.weekday() == 6 and local.hour >= 18)):
            return
        sunday = local.date() - timedelta(days=(local.weekday() + 1) % 7)
        start = iso(datetime.combine(sunday, datetime.min.time(), tzinfo=ET).astimezone(UTC))
        if self.db.query(
            "SELECT 1 FROM alerts WHERE kind = 'agenda' AND delivered = 1 AND channel = ? AND t_alert >= ? LIMIT 1", (self.notifier.channel, start)
        ):
            return
        rows = [
            dict(r) for r in self.db.upcoming_events(local.date(), until=local.date() + timedelta(days=14))
            if r["major"] or r["symbol"] in self.watchlist or r["kind"] == EventKind.CLOSING.value
        ]  # fmt: skip
        if not rows:
            return
        messages = build_agenda_message(rows, local.date(), self.watchlist)
        ok, err = await self.notifier.send(messages)
        self.db.insert_alert(
            score_id=None, news_id=None, kind="agenda", tier=None, channel=self.notifier.channel, t_alert=now, latency_seconds=None,
            delivered=ok, error=err, payload=messages[0],
        )  # fmt: skip
