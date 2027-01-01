"""Radar d'événements à venir : enregistre, alerte à la découverte, rappelle à J-7 et J-1, agenda du dimanche soir.

Trois sources : tous les communiqués lus par le bot, les dépôts SEC des titres de la liste de suivi, et les événements
saisis à la main dans config/events.yaml (réunion locale, date lue dans un journal…).
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING

import httpx

from catalyst.analyst.event_judge import EventVerdict
from catalyst.config import AppConfig
from catalyst.events.extract import EventKind, extract_events
from catalyst.events.history import ContractHistory, fetch_contracts, measure, short_name, summarize
from catalyst.events.major import is_major, is_tradable, major_from_history, needs_judgement
from catalyst.extract.validate import name_in_text
from catalyst.extract.deterministic import choose_listing, parse
from catalyst.ingest.edgar import EdgarClient, SearchHit
from catalyst.market.base import MarketDataProvider
from catalyst.market.fx import FxRates
from catalyst.models import MarketData, NewsItem
from catalyst.notify.discord import Notifier
from catalyst.notify.events import KIND_LABELS, build_agenda_message, build_event_message
from catalyst.quant.trend import Trend, compute_trend
from catalyst.store.db import Database
from catalyst.textutil import fold
from catalyst.timeutil import ET, UTC, et_date, iso
from catalyst.verify import Verification, apply_fact_check, load

if TYPE_CHECKING:
    from catalyst.analyst.agents import AnalystWorkflow

log = logging.getLogger(__name__)

# Nouvelle écartée par les mots-clés, mais dont le titre ou le résumé annonce une date : son texte complet vaut la lecture.
_HINT_RE = re.compile(
    r"special meeting|pdufa|target action date|advisory committee|public hearing|no later than|will vote|to vote on|"
    r"contingent (?:up)?on|assemblee extraordinaire|audience publique|au plus tard"
)
SEC_CHARS = 80_000


REGULATORY_PHRASES = ("target action date", "PDUFA", "advisory committee meeting")
_MOVED_RE = re.compile(r"\bnow\b|\bnew\b|extend|revised|postpone|delay")
_EX_PREFIX_RE = re.compile(r"^EX-\S+\s+\d+\s+\S+\.html?\s+(?:EX-\S+\s+)*(?:Document\s+)?", re.IGNORECASE)
_JUNK_TITLE_RE = re.compile(
    r"(?i)exhibit|\bex-?\d|iso4217|securities and exchange|form 8-k|commission file|for immediate release|@|https?:|\.htm|\d{6}|forward-looking"
)
_MONTHS_EN = "January February March April May June July August September October November December".split()


def market_phrases(today: date) -> list[str]:
    """Formules cherchées dans les 8-K : décisions datées, puis échéances du mois courant et des deux suivants."""
    months = [_MONTHS_EN[(today.month - 1 + i) % 12] for i in range(3)]
    return [*REGULATORY_PHRASES, "notice of award", "final investment decision",
            *(f"{lead} {m}" for m in months for lead in ("no later than", "on or before", "expected by", "deadline of"))]  # fmt: skip


def headline(text: str) -> str | None:
    """Titre du communiqué joint : première ligne assez longue qui n'est ni l'en-tête de l'annexe ni celui du formulaire."""
    lines = [_EX_PREFIX_RE.sub("", x) for x in text.splitlines()[:8]]
    return next((x for x in lines if 30 <= len(x) <= 250 and not _JUNK_TITLE_RE.search(x)), None)


def _around(text: str, quote: str, width: int = 5000) -> str:
    """Passage de `width` caractères centré sur la phrase : ce que l'IA lira."""
    at = text.find(quote.strip("…")[:80])
    start = max(0, at - width // 2) if at > 0 else 0
    return text[start : start + width]


def hints_at_event(item: NewsItem) -> bool:
    return bool(_HINT_RE.search(fold(f"{item.title}\n{item.summary}")))


class EventRadar:
    def __init__(
        self, cfg: AppConfig, db: Database, *, provider: MarketDataProvider, fx: FxRates, notifier: Notifier | None,
        http: httpx.AsyncClient, edgar: EdgarClient, clock: Callable[[], datetime], analyst: AnalystWorkflow | None = None,
    ):  # fmt: skip
        self.cfg, self.settings = cfg, cfg.settings.events
        self.db, self.provider, self.fx, self.notifier = db, provider, fx, notifier
        self.http, self.edgar, self.clock, self.analyst = http, edgar, clock, analyst
        self.watchlist = {s.upper() for s in cfg.events.watchlist}
        self._last_tick: datetime | None = None
        self._last_sec: datetime | None = None
        self._last_market: datetime | None = None
        self._market_until: date | None = None
        self._working: asyncio.Task | None = None
        self._histories: dict[str, tuple[datetime, ContractHistory | None]] = {}
        self._ai_calls: list[datetime] = []
        self._retry_at: dict[int, datetime] = {}

    # ------------------------------------------------------------- collecte
    def register(self, item: NewsItem) -> int:
        """Événements à venir d'un communiqué ; renvoie le nombre de nouveautés."""
        listing = choose_listing(parse(item).issuer_listings, self.cfg.settings.listing.exchange_priority)
        return self._store(listing.yahoo_symbol, item) if listing else 0

    def _store(self, symbol: str, item: NewsItem) -> int:
        today = et_date(self.clock())
        found = [e for e in extract_events(item.text, et_date(item.t_published or item.t_seen), self.settings.extract_horizon_days) if e.day >= today]
        if not found:
            return 0
        added = sum(
            self.db.insert_event(
                symbol=symbol, day=ev.day.isoformat(), kind=ev.kind.value, by=ev.by, title=item.title, quote=ev.quote, url=item.url,
                source=item.source, level="MAJOR" if symbol in self.watchlist else None,
                amount_usd=None if ev.kind is EventKind.REGULATORY else self._amount_usd(item, ev.quote, symbol),
                t_seen=self.clock(), published=item.t_published, context=_around(item.text, ev.quote),
            )
            for ev in found
        )  # fmt: skip
        for ev in found:
            if ev.kind is EventKind.REGULATORY and item.t_published and _MOVED_RE.search(fold(ev.quote)):
                self.db.supersede_events(symbol, ev.kind.value, ev.day.isoformat(), item.t_published)
        if added:
            log.info("événements à venir : %d pour %s (%s)", added, symbol, item.title[:80])
        return added

    def _amount_usd(self, item: NewsItem, quote: str, symbol: str) -> float | None:
        """Montant en jeu : celui de la phrase ou du titre. Un montant cité ailleurs dans le texte n'a souvent aucun rapport."""
        det = parse(item.model_copy(update={"title": quote, "body": item.title, "summary": ""}))
        money = det.primary_money
        if money is None:
            return None
        rate, _ = self.fx.to_usd(money.currency or parse(item).doc_currency or ("CAD" if "." in symbol else "USD"))
        return money.value * rate if rate else None

    def load_manual(self) -> int:
        today = et_date(self.clock())
        return sum(
            self.db.insert_event(
                symbol=e.symbol.upper(), day=e.date.isoformat(), kind=e.kind.value, by=e.by, title=e.title, quote=e.details,
                url=e.url, source="config/events.yaml", level="MAJOR", amount_usd=None, t_seen=self.clock(),
            )
            for e in self.cfg.events.events
            if e.date >= today
        )  # fmt: skip

    async def scan_sec(self) -> int:
        """Dépôts 8-K récents des titres suivis (document principal et communiqués joints)."""
        added, since = 0, self.clock() - timedelta(days=self.settings.sec_lookback_days)
        for symbol in sorted(s for s in self.watchlist if "." not in s):
            for filing in await self.edgar.recent_filings(symbol, since, form="8-K", count=40):
                if not filing.url or self.db.event_doc_read(filing.url):
                    continue
                try:
                    for doc in await self.edgar.documents(filing.url):
                        added += self._store(symbol, await self._sec_item(doc, filing.filed_at or self.clock(), filing.label(), filing.url))
                except httpx.HTTPError as exc:
                    log.warning("dépôt SEC illisible %s : %r", filing.url, exc)
                    continue
                self.db.mark_event_doc(filing.url)
        return added

    async def scan_market(self) -> int:
        """8-K de toutes les sociétés américaines qui contiennent une formule d'événement daté (recherche plein texte SEC)."""
        today, added, complete = et_date(self.clock()), 0, True
        # Un jour de recouvrement : la SEC indexe certains dépôts avec du retard ; les documents déjà lus sont sautés.
        hits: dict[str, SearchHit] = {}
        for phrase in market_phrases(today):
            days = self.settings.regulatory_lookback_days if phrase in REGULATORY_PHRASES else self.settings.market_lookback_days
            start = (self._market_until or today - timedelta(days=days)) - timedelta(days=1)
            found = await self.edgar.search(phrase, start, today)
            complete &= found is not None
            hits |= {h.url: h for h in found or [] if not self.db.event_doc_read(h.url)}
        # Du plus ancien au plus récent : une date reportée remplace alors la précédente. Quatre lectures à la fois.
        ordered = sorted(hits.values(), key=lambda h: h.filed)
        for i in range(0, len(ordered), 4):
            batch = ordered[i : i + 4]
            items = await asyncio.gather(*(self._hit_item(h) for h in batch))
            for hit, item in zip(batch, items):
                if item is not None:
                    self.db.mark_event_doc(hit.url)
                    added += self._store(hit.ticker.replace(".", "-"), item)
        if complete:
            self._market_until = today
        return added

    async def _hit_item(self, hit: SearchHit) -> NewsItem | None:
        try:
            return await self._sec_item(hit.url, datetime.combine(hit.filed, time(12), tzinfo=ET), hit.label, hit.url, titled=hit.press_release)
        except httpx.HTTPError as exc:
            log.info("document SEC illisible %s : %r", hit.url, exc)
            return None

    async def _sec_item(self, doc: str, filed: datetime, label: str, link: str, titled: bool = True) -> NewsItem:
        text = (await self.edgar.text(doc))[:SEC_CHARS]
        return NewsItem(source="SEC EDGAR", url=link, title=(titled and headline(text)) or f"Dépôt SEC {label}", body=text, t_published=filed, t_seen=self.clock())

    # ------------------------------------------------------------- envoi
    async def tick(self, force: bool = False) -> int:
        now = self.clock()
        if not self.settings.enabled:
            return 0
        if not force and self._last_tick is not None and now - self._last_tick < timedelta(minutes=self.settings.check_interval_minutes):
            return 0
        self._last_tick = now
        self.load_manual()
        # En tâche de fond : lire la SEC et interroger l'IA prend des minutes, la surveillance des nouvelles ne doit pas attendre.
        if self._working is None or self._working.done():
            self._working = asyncio.create_task(self._work(now))
        return await self._working if force else 0

    async def _work(self, now: datetime) -> int:
        try:
            if self.settings.sec_enabled:
                await self._collect(now)
            if self.notifier is None:
                return 0
            sent = await self._send_due(now)
            await self._maybe_agenda(now)
            return sent
        except Exception:  # noqa: BLE001 — tâche de fond : sans ceci, l'erreur serait muette
            log.exception("radar d'événements en échec")
            return 0

    async def _collect(self, now: datetime) -> None:
        try:
            if self.watchlist and (self._last_sec is None or now - self._last_sec >= timedelta(hours=self.settings.sec_interval_hours)):
                self._last_sec = now
                await self.scan_sec()
            if self.settings.market_scan and (self._last_market is None or now - self._last_market >= timedelta(hours=self.settings.market_scan_hours)):
                self._last_market = now
                await self.scan_market()
        except Exception:  # noqa: BLE001 — une panne de la SEC ne doit pas arrêter le radar
            log.exception("lecture de la SEC en échec")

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
        new_today = self.db.query(
            "SELECT COUNT(*) n FROM alerts WHERE kind = 'event' AND tier = 'NEW' AND delivered = 1 AND channel = ? AND t_alert >= ?",
            (channel, day_start),
        )[0]["n"]
        markets: dict[str, MarketData] = {}
        for row in self.db.upcoming_events(today):
            if row["level"] == "MINOR":
                continue
            days_left = (date.fromisoformat(row["day"]) - today).days
            done = self.db.event_stages(row["id"], channel)
            stage = self._stage(days_left, done)
            if stage is None or self._retry_at.get(row["id"], now) > now:
                continue
            if not done and new_today >= self.settings.max_alerts_per_day:
                continue  # plafond des nouveautés atteint : suite demain ; les rappels, eux, partent toujours
            symbol = row["symbol"]
            if symbol not in markets:
                try:
                    markets[symbol] = await asyncio.to_thread(self.provider.fetch, symbol)
                except Exception as exc:  # noqa: BLE001 — la date reste utile sans les cours
                    log.warning("tendance de %s indisponible : %r", symbol, exc)
                    markets[symbol] = MarketData(symbol=symbol, provider="none", fetched_at=now)
            md = markets[symbol]
            trend = compute_trend(md.daily_bars())
            ai: EventVerdict | None = EventVerdict.model_validate_json(row["ai"]) if row["ai"] else None
            if row["level"] is None:
                if needs_judgement(row["kind"], row["amount_usd"]):
                    verdict, ai = await self._judge(dict(row), md, trend)
                else:
                    verdict = is_major(row["kind"], row["quote"] or "", row["amount_usd"], md, self._rate(symbol, md), self.settings)
                if verdict is None:  # cours indisponibles : on rejuge plus tard
                    self._retry_at[row["id"]] = now + timedelta(hours=6)
                    continue
                self.db.set_event_level(row["id"], "MAJOR" if verdict else "MINOR", ai.model_dump_json() if ai else None)
                if not verdict:
                    continue
            check = None
            if self.cfg.settings.quality.enabled:
                check = load(self.db, f"event:{row['id']}") or await self._verify(dict(row), md)
                if check.state == "REJETEE":
                    log.info("événement écarté %s %s : %s", symbol, row["day"], " ; ".join(check.problems()))
                    self.db.set_event_level(row["id"], "MINOR")
                    continue
            history = await self.history(symbol, md) if row["kind"] in ("CONTRACT", "DEADLINE") else None
            messages = build_event_message(dict(row), days_left, trend, md, reminder=bool(done), history=history, ai=ai, check=check)
            ok, err = await self.notifier.send(messages)
            self.db.insert_alert(
                score_id=None, news_id=None, kind="event", tier="REMINDER" if done else "NEW", channel=channel, t_alert=now, latency_seconds=None,
                delivered=ok, error=err, payload=messages[0],
            )  # fmt: skip
            if ok:
                self.db.mark_event_stage(row["id"], stage, channel, now)
                sent += 1
                new_today += not done
        return sent

    # ------------------------------------------------------------- validation
    async def _verify(self, row: dict, md: MarketData) -> Verification:
        """La date, la société et le montant sont-ils bien dans le document d'origine ? Une date saisie à la main est celle de l'utilisateur."""
        check = Verification()
        if row["source"] == "config/events.yaml":
            check.add("source", "OK", "date saisie à la main")
            check.ai_read = True
            return check
        text = f"{row['title']}\n{row['context'] or row['quote'] or ''}"
        named = bool(md.long_name) and name_in_text(md.long_name or "", text)
        check.add("société", "OK" if named else "WARN", "société citée dans le document" if named else "nom de la société non retrouvé dans l'extrait")
        check.add("source", "OK", "document officiel")
        if self.cfg.settings.quality.ai_fact_check and self.analyst is not None:
            when = f"{'au plus tard le ' if row['by'] else 'le '}{row['day']}"
            claims = {"date": f"l'événement est prévu {when}", "événement": KIND_LABELS.get(row["kind"], row["kind"])}
            if row["amount_usd"]:
                claims["montant"] = f"environ {row['amount_usd']:,.0f} USD (converti), pour cet événement précis"
            try:
                answer = await self.analyst.check_facts(claims, text)
            except Exception:  # noqa: BLE001 — sans l'IA, l'événement reste « à confirmer »
                log.exception("relecture de l'événement %s en échec", row["symbol"])
                answer = None
            apply_fact_check(check, claims, answer, text)
        if check.ai_read or self.analyst is None:  # IA en panne : on réessaiera au prochain rappel
            self.db.save_verification(f"event:{row['id']}", check.model_dump_json(), self.clock())
        return check

    # ------------------------------------------------------------- contrats sans montant
    async def _judge(self, row: dict, md: MarketData, trend: Trend) -> tuple[bool | None, EventVerdict | None]:
        tradable = is_tradable(md, self._rate(row["symbol"], md), self.settings)
        if not tradable:  # inutile de dépenser un appel d'IA pour une société trop petite
            return tradable, None
        history = await self.history(row["symbol"], md)
        if self.analyst is None or not self.settings.ai_judge:
            return row["kind"] == "CONTRACT" and major_from_history(history, trend.daily_move, self.settings), None
        now = self.clock()
        self._ai_calls = [t for t in self._ai_calls if now - t < timedelta(hours=24)]
        if len(self._ai_calls) >= self.settings.ai_max_per_day:
            return None, None
        self._ai_calls.append(now)
        facts = {
            "ticker": row["symbol"], "societe": md.long_name, "secteur": md.sector, "capitalisation": md.market_cap, "devise": md.quote_currency,
            "revenus_12_mois": md.revenue_ttm, "date_evenement": row["day"], "au_plus_tard": bool(row["by"]), "titre": row["title"],
            "phrase": row["quote"], "mouvement_quotidien_normal": trend.daily_move,
            "contrats_passes": history.as_dict() if history else "historique indisponible",
        }  # fmt: skip
        verdict = await self.analyst.judge_event(facts, row["context"] or row["quote"] or "")
        return (None if verdict is None else verdict.importance == "majeure"), verdict

    async def history(self, symbol: str, md: MarketData) -> ContractHistory | None:
        """Contrats annoncés depuis un an dans la presse, avec la réaction de l'action. None = source en panne."""
        now = self.clock()
        cached = self._histories.get(symbol)
        if cached and now - cached[0] < timedelta(hours=24):
            return cached[1]
        try:
            history = await self._read_history(symbol, md)
        except Exception as exc:  # noqa: BLE001 — l'historique est un complément
            log.warning("contrats passés de %s indisponibles : %r", symbol, exc)
            history = None
        self._histories[symbol] = (now, history)
        return history

    async def _read_history(self, symbol: str, md: MarketData) -> ContractHistory | None:
        name = short_name(md.long_name)
        if name is None:
            return None
        contracts = (await fetch_contracts(self.http, symbol.split(".")[0], name))[: self.settings.history_contracts]
        for c in contracts:
            measure(c, md.daily_bars())
        return summarize(contracts)

    def _rate(self, symbol: str, md: MarketData) -> float | None:
        return self.fx.to_usd(md.quote_currency or ("CAD" if "." in symbol else "USD"))[0]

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
            if r["level"] == "MAJOR"
        ]  # fmt: skip
        if not rows:
            return
        messages = build_agenda_message(rows, local.date(), self.watchlist)
        ok, err = await self.notifier.send(messages)
        self.db.insert_alert(
            score_id=None, news_id=None, kind="agenda", tier=None, channel=self.notifier.channel, t_alert=now, latency_seconds=None,
            delivered=ok, error=err, payload=messages[0],
        )  # fmt: skip
