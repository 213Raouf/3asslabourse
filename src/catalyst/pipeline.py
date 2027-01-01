"""Orchestrateur asynchrone : ingestion -> extraction vérifiée -> quant -> alerte, tout journalisé.

Entonnoir de coûts : chaque étape coûteuse (texte complet, LLM, données de marché) n'est
exécutée que pour les nouvelles qui ont passé l'étape gratuite précédente.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

import httpx

from catalyst.config import AppConfig, FeedConfig
from catalyst.events.radar import EventRadar, hints_at_event
from catalyst.extract.deterministic import parse, rules_extraction, ticker_context
from catalyst.extract.llm import LLMExtractor
from catalyst.extract.validate import build_catalyst, check_against_market
from catalyst.ingest.dedupe import Deduplicator
from catalyst.ingest.edgar import EdgarClient
from catalyst.ingest.keywords import KeywordFilter, KeywordResult
from catalyst.ingest.rss import FeedPoller, fetch_full_text
from catalyst.ingest.stream import Headline, NewsStream
from catalyst.market.base import MarketDataProvider
from catalyst.market.fx import FxRates
from catalyst.market.halts import HaltRegistry, parse_halt_notice
from catalyst.market.scanner import Mover, ScannerThresholds, fetch_movers, match_news, name_matches
from catalyst.models import (
    Catalyst,
    EventType,
    Firmness,
    MarketData,
    Flag,
    HaltStatus,
    MarketFeatures,
    NewsItem,
    NewsStatus,
    ScoreResult,
    Tier,
)
from catalyst.notify.discord import (
    Notifier,
    build_alert_messages,
    build_analysis_message,
    build_digest_message,
    build_startup_message,
    build_triage_message,
    build_gap_message,
    build_halt_message,
    build_mover_message,
    build_us_halt_message,
)
from catalyst.notify.format import fmt_time_et
from catalyst.notify.shortlist import build_shortlist_message
from catalyst.outcomes.digest import summarize_day
from catalyst.outcomes.shortlist import build_shortlist
from catalyst.outcomes.tracker import OutcomeTracker, outcome_targets
from catalyst.quant.features import build_features
from catalyst.quant.quality import is_big_enough
from catalyst.quant.score import score_event
from catalyst.store.db import Database
from catalyst.textutil import normalize_ws, title_hash
from catalyst.timeutil import ET, UTC, iso, market_of, parse_iso, session_state, utcnow
from catalyst.verify import (
    Verification, apply_fact_check, news_claims, parse_headlines, recycled_in_press, same_announcement, verify_news,
)  # fmt: skip

if TYPE_CHECKING:
    from catalyst.analyst.fast_lane import FastVerdict
    from catalyst.analyst.agents import AnalystWorkflow, WorkflowResult
    from catalyst.outcomes.digest import DaySummary

log = logging.getLogger(__name__)

RESUME_SETTLE_MINUTES = 5  # après la levée d'un halt, attendre les premières transactions avant le suivi
LOOP_SECONDS = 1.0
FAST_FEEDS = ("prnewswire", "globenewswire_public", "cnw_en")  # relus dès qu'un titre Benzinga arrive
MAX_PARALLEL = 6  # nouvelles analysées en même temps : au-delà, Yahoo limite le débit
PRESS_GRACE_SECONDS = 3.0  # voie rapide : attente de Google Actualités une fois la réponse de l'IA reçue
LIST_CANDIDATES = 12  # titres soumis à l'IA pour la liste du soir
_TIER_RANK = {Tier.A: 0, Tier.B: 1, Tier.C: 2}


@dataclass
class ProcessResult:
    status: str
    news_id: int | None = None
    catalyst: Catalyst | None = None
    features: MarketFeatures | None = None
    score: ScoreResult | None = None
    score_id: int | None = None
    alerted: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass
class RecheckItem:
    """Alerte reçue hors séance ou pendant un halt : à re-mesurer quand le marché pourra la juger."""

    news: NewsItem
    catalyst: Catalyst
    catalyst_id: int
    tier: Tier
    price: float | None
    was_halted: bool
    created: datetime
    resumed_seen_at: datetime | None = None
    # Suivi « silencieux » : la nouvelle n'a pas été alertée (ex. rachat annoncé avant l'ouverture : l'écart restant vers
    # le prix offert n'est mesurable qu'une fois le titre échangé). Message seulement si le suivi atteint le niveau minimal.
    silent: bool = False


class Pipeline:
    def __init__(
        self,
        cfg: AppConfig,
        db: Database,
        *,
        provider: MarketDataProvider,
        fx: FxRates,
        notifier: Notifier | None,
        http: httpx.AsyncClient,
        llm: LLMExtractor | None = None,
        analyst: AnalystWorkflow | None = None,
        fetch_bodies: bool = True,
        clock: Callable[[], datetime] = utcnow,
    ):
        self.clock = clock
        self.analyst = analyst
        self._background: set[asyncio.Task] = set()
        self._rechecks: dict[int, RecheckItem] = {}
        self._us_halts_alerted: set[tuple[str, str]] = set()
        self.cfg = cfg
        self.db = db
        self.provider = provider
        self.fx = fx
        self.notifier = notifier
        self.http = http
        self.llm = llm
        self.fetch_bodies = fetch_bodies
        self.keywords = KeywordFilter(cfg.keywords)
        # Fenêtre anti-doublon ≥ âge maximal des nouvelles lues : sinon un communiqué de 30 h relu par un flux thématique
        # (nouveau flux, redémarrage) passait pour neuf et pouvait être alerté une deuxième fois.
        self.dedupe = Deduplicator(db, window_hours=max(24.0, cfg.sources.max_item_age_hours + 12.0))
        self.halts = HaltRegistry(db)
        self.poller = FeedPoller(http, cfg.sources.request_timeout_seconds)
        self.tracker = OutcomeTracker(db, provider)
        self.min_tier = Tier(cfg.settings.notifier.min_tier)
        self.started_at = clock()
        self.edgar = EdgarClient(http, cfg.sources.user_agent)
        self.events = EventRadar(
            cfg, db, provider=provider, fx=fx, notifier=notifier, http=http, edgar=self.edgar, clock=clock,
            analyst=analyst,
        )
        self._last_cycle_at: datetime | None = None
        self._feed_last_ok: dict[str, datetime] = {}
        self.overflows: list[tuple[str, datetime]] = []  # (flux, heure) : flux saturé, communiqués probablement perdus
        self._last_scan: datetime | None = None
        self.quality = cfg.settings.quality
        self._jobs: dict[str, asyncio.Task] = {}
        self._next_run: dict[str, float] = {}
        self._processing: set[asyncio.Task] = set()
        self._slots = asyncio.Semaphore(MAX_PARALLEL)
        self._symbol_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    # ------------------------------------------------------------------ boucle
    async def poll_once(self) -> dict[str, int]:
        """Un tour complet, jusqu'à la dernière nouvelle traitée (« run --once »)."""
        stats: dict[str, int] = {}
        feeds = [f for f in self.cfg.sources.feeds if f.enabled and f.url]
        self._start("halts", self._refresh_us_halts)
        tasks = [t for batch in await asyncio.gather(*(self._read_feed(f, stats) for f in feeds)) for t in batch]
        await asyncio.gather(self._jobs["halts"], *tasks)
        if self._rechecks:
            await self._safely("rechecks", self.run_rechecks)
        return stats

    async def _read_feed(self, feed: FeedConfig, stats: dict[str, int] | None = None) -> list[asyncio.Task]:
        """Lit un flux et lance le traitement de chaque nouvelle sans attendre les autres flux ni les autres nouvelles."""
        batch = await self.poller.poll(feed)
        self._detect_overflow([feed], [batch])
        items = sorted(batch, key=lambda i: i.t_published or i.t_seen)
        max_age = self.cfg.sources.max_item_age_hours
        if max_age > 0:
            cutoff = self.clock() - timedelta(hours=max_age)
            items = [i for i in items if i.t_published is None or i.t_published >= cutoff]
        tasks = []
        for item in items:
            if self.dedupe.already_seen(item):
                self._count(stats, "SKIPPED")
                continue
            task = asyncio.create_task(self._process_safely(item, feed.fetch_full_text, stats))
            self._processing.add(task)
            task.add_done_callback(self._processing.discard)
            tasks.append(task)
        return tasks

    @staticmethod
    def _count(stats: dict[str, int] | None, status: str) -> None:
        if stats is not None:
            stats[status] = stats.get(status, 0) + 1

    async def _process_safely(self, item: NewsItem, fetch_body: bool, stats: dict[str, int] | None) -> None:
        try:
            result = await self.process(item, fetch_body=fetch_body)
        except Exception:  # une nouvelle mal formée ne doit jamais arrêter la boucle
            log.exception("erreur sur %r", item.title)
            self._count(stats, "ERROR")
            return
        self._count(stats, result.status)
        if result.status not in ("SKIPPED", NewsStatus.FILTERED, NewsStatus.DUPLICATE):
            log.info("%s : %s", result.status, item.title[:90])

    def on_headline(self, headline: Headline) -> None:
        """Titre Benzinga : noté pour mesurer son avance, et les flux officiels sont relus au prochain tour de boucle (1 s au plus)."""
        if headline.symbols and self.db.insert_headline(
            headline.id, headline.symbols, headline.headline, headline.url, headline.created_at, self.clock()
        ):  # fmt: skip
            for name in FAST_FEEDS:
                self._next_run.pop(f"flux {name}", None)

    async def _refresh_us_halts(self) -> None:
        halts = self.cfg.sources.halts
        if halts.enabled and halts.nasdaq_rss and await self.halts.refresh_us(self.http, halts.nasdaq_rss):
            self._start("halt_alerts", self._us_halt_prealerts)

    # Travaux de fond : chacun a son rythme et n'attend jamais les autres ; un travail encore en cours n'est pas relancé
    def _start(self, name: str, job: Callable[[], Awaitable[object]]) -> None:
        running = self._jobs.get(name)
        if running is None or running.done():
            self._jobs[name] = asyncio.create_task(self._safely(name, job))

    def _every(self, name: str, seconds: float, job: Callable[[], Awaitable[object]]) -> None:
        now = asyncio.get_running_loop().time()
        if now >= self._next_run.get(name, 0.0):
            self._next_run[name] = now + seconds
            self._start(name, job)

    @staticmethod
    async def _safely(name: str, job: Callable[[], Awaitable[object]]) -> None:
        try:
            await job()
        except Exception:  # un travail en échec ne doit jamais arrêter la surveillance
            log.exception("%s en échec", name)

    def _detect_overflow(self, feeds, batches) -> None:  # noqa: ANN001
        """Un flux qui ne renvoie QUE des nouveautés a probablement débordé : PR Newswire ne garde que 20 communiqués, et
        le 24/11 à 8 h 02 et 9 h 02 il en avait publié davantage entre deux lectures (les autres sont perdus)."""
        now = self.clock()
        for feed, batch in zip(feeds, batches):
            if not batch:
                if feed.name not in self.poller.last_error:  # lu sans erreur, rien de neuf
                    self._feed_last_ok[feed.name] = now
                continue
            last_ok = self._feed_last_ok.get(feed.name)
            self._feed_last_ok[feed.name] = now
            if last_ok is None or now - last_ok > timedelta(minutes=5) or len(batch) < 10:
                continue  # 1re lecture ou reprise après une pause : signalée ailleurs (message de reprise)
            if not any(self.dedupe.already_seen(item) for item in batch):
                self.overflows.append((feed.name, now))
                log.warning("flux %s saturé : %d communiqués tous nouveaux, d'autres ont probablement été perdus", feed.name, len(batch))

    async def drain(self) -> None:
        """Attend la fin des tâches de fond (analyses IA) : utile pour « run --once » et « inject »."""
        if "halt_alerts" in self._jobs:
            await self._jobs["halt_alerts"]
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)

    async def run_forever(self) -> None:
        interval = self.cfg.sources.poll_interval_seconds
        feeds = [f for f in self.cfg.sources.feeds if f.enabled and f.url]
        await self.announce_start()
        if self.cfg.sources.benzinga_stream and self.cfg.alpaca_paper_keys:
            self._start("flux Benzinga", NewsStream(self.cfg.alpaca_paper_keys, self.on_headline).run_forever)
        try:
            while True:
                await self._safely("avis de reprise", self.check_gap)
                self._every("halts", interval, self._refresh_us_halts)
                for feed in feeds:
                    self._every(f"flux {feed.name}", feed.poll_seconds or interval, partial(self._read_feed, feed))
                self._every("suivi des alertes", 10, self.run_rechecks)
                self._every("mesure des résultats", self.cfg.settings.outcomes.track_interval_minutes * 60, self.tracker.run_once)
                self._every("scanner de marché", 10, self.maybe_scan)
                self._every("radar d'événements", 10, self.events.tick)
                self._every("bilan quotidien", 30, self.maybe_send_digest)
                await asyncio.sleep(LOOP_SECONDS)
        finally:
            for task in (*self._jobs.values(), *self._processing):
                task.cancel()

    async def check_gap(self, now: datetime | None = None) -> float | None:
        """Le bot reprend après une longue pause (veille du PC, réseau coupé) : on le dit, durée comprise."""
        now = now or self.clock()
        last, self._last_cycle_at = self._last_cycle_at, now
        if last is None:
            return None
        gap_min = (now - last).total_seconds() / 60
        threshold = self.cfg.settings.notifier.gap_notice_minutes
        if gap_min < max(threshold, 3 * self.cfg.sources.poll_interval_seconds / 60):
            return None
        log.warning("reprise après %.0f min sans lecture (veille du PC ?)", gap_min)
        payload = {"from": iso(last), "to": iso(now), "minutes": round(gap_min, 1)}
        ok, err, channel = False, None, "none"
        if self.notifier is not None and not self.quality.enabled:  # sinon : seulement dans le message du soir
            ok, err = await self.notifier.send(build_gap_message(last, now))
            channel = self.notifier.channel
        self.db.insert_alert(
            score_id=None, news_id=None, kind="gap", tier=None, channel=channel, t_alert=now, latency_seconds=None,
            delivered=ok, error=err, payload=payload,
        )  # fmt: skip
        return gap_min

    # ------------------------------------------------------------- état du bot (démarrage, bilan quotidien)
    async def announce_start(self) -> None:
        cfg = self.cfg.settings.notifier
        if not cfg.startup_message or self.notifier is None:
            return
        if self.quality.enabled and self._sent_since("startup", self._day_start(self.clock())):
            return  # le bot redémarre : un seul message « démarré » par jour suffit
        feeds = sum(1 for f in self.cfg.sources.feeds if f.enabled and f.url)
        messages = build_startup_message(feeds, self.min_tier.value, self.cfg.sources.poll_interval_seconds)
        ok, err = await self.notifier.send(messages)
        self.db.insert_alert(
            score_id=None, news_id=None, kind="startup", tier=None, channel=self.notifier.channel, t_alert=self.clock(),
            latency_seconds=None, delivered=ok, error=err, payload=messages[0],
        )  # fmt: skip

    async def maybe_send_digest(self, now: datetime | None = None) -> bool:
        """Un bilan par jour de semaine, après `digest_after_minutes_et` (heure de l'Est), même si le bot redémarre."""
        cfg = self.cfg.settings.notifier
        if not cfg.daily_digest or self.notifier is None:
            return False
        now = now or self.clock()
        local = now.astimezone(ET)
        if local.weekday() >= 5 or local.hour * 60 + local.minute < cfg.digest_after_minutes_et:
            return False
        day = local.date()
        day_start = self._day_start(now)
        if self.db.query("SELECT 1 FROM alerts WHERE kind = 'digest' AND t_alert >= ? LIMIT 1", (iso(day_start),)):
            return False
        summary = summarize_day(self.db, day, b_min_materiality=self.cfg.thresholds.tiers.b_min_materiality)
        errors = sorted(self.poller.last_error)
        overflows = [(feed, at) for feed, at in self.overflows if at >= day_start]
        if self.quality.enabled:
            messages = await self._shortlist_messages(summary, now, errors, overflows)
        else:
            messages = build_digest_message(summary, self.started_at, errors, self.min_tier.value, overflows=overflows)
        ok, err = await self.notifier.send(messages)
        self.db.insert_alert(
            score_id=None, news_id=None, kind="digest", tier=None, channel=self.notifier.channel, t_alert=now,
            latency_seconds=None, delivered=ok, error=err, payload=messages[0],
        )  # fmt: skip
        return ok

    async def _shortlist_messages(self, summary: DaySummary, now: datetime, errors: list[str], overflows: list[tuple[str, datetime]]) -> list[dict]:
        """« À analyser » : tout ce qui est arrivé depuis la liste précédente, trié, puis choisi par l'IA si elle répond."""
        assert self.notifier is not None
        last = self.db.query(
            "SELECT MAX(t_alert) t FROM alerts WHERE kind = 'digest' AND delivered = 1 AND channel = ?", (self.notifier.channel,)
        )[0]["t"]  # fmt: skip
        since = max(parse_iso(last) or self._day_start(now), now - timedelta(days=4))
        candidates = build_shortlist(self.db, since, self.fx, self.quality)[:LIST_CANDIDATES]
        picks = None
        if candidates and self.quality.list_ai and self.analyst is not None:
            try:
                picks = await self.analyst.pick_day(candidates, self.quality.list_size)
            except Exception:  # sans l'IA, le classement du bot suffit
                log.exception("choix de l'IA en échec")
        return build_shortlist_message(
            candidates[: self.quality.list_size] if picks is None else picks, summary, ai=picks is not None,
            pings=self._pings_today(now), held=self._held_since(since), feeds_in_error=errors, overflows=overflows,
        )  # fmt: skip

    def _held_since(self, since: datetime) -> int:
        return self.db.query("SELECT COUNT(DISTINCT news_id) n FROM alerts WHERE kind = 'held' AND t_alert >= ?", (iso(since),))[0]["n"]

    def _day_start(self, now: datetime) -> datetime:
        return datetime.combine(now.astimezone(ET).date(), datetime.min.time(), tzinfo=ET).astimezone(UTC)

    def _sent_since(self, kinds: str, since: datetime) -> int:
        names = kinds.split(",")
        return self.db.query(
            f"SELECT COUNT(*) n FROM alerts WHERE kind IN ({','.join('?' * len(names))}) AND delivered = 1 AND channel = ? AND t_alert >= ?",
            (*names, self.notifier.channel if self.notifier else "none", iso(since)),
        )[0]["n"]

    def _pings_today(self, now: datetime) -> int:
        return self._sent_since("catalyst,halt_us,halt_ca,mover", self._day_start(now))

    # --------------------------------------------------------------- ingestion
    async def process(self, item: NewsItem, fetch_body: bool = True) -> ProcessResult:
        now = self.clock()
        if self.dedupe.already_seen(item):
            return ProcessResult(status="SKIPPED")
        thash = title_hash(item.title)

        notice = parse_halt_notice(item.title)
        if notice is not None:
            news_id = self.db.insert_news(item, thash, NewsStatus.HALT_NOTICE)
            self.halts.record_notice(notice, item.t_published or item.t_seen)
            if notice.status == "HALTED" and self.cfg.settings.notifier.notify_halts and self.notifier:
                messages = build_halt_message(notice.symbol, notice.source, fmt_time_et(item.t_published))
                ok, err = await self.notifier.send(messages)
                self.db.insert_alert(
                    score_id=None, news_id=news_id, kind="halt", tier=None, channel=self.notifier.channel,
                    t_alert=self.clock(), latency_seconds=None, delivered=ok, error=err, payload=messages[0],
                )  # fmt: skip
            elif notice.status == "HALTED" and self.cfg.settings.notifier.ca_halt_alerts and self.notifier:
                self._spawn(self._ca_halt_prealert(notice.symbol, item.t_published or item.t_seen, news_id))
            return ProcessResult(status=NewsStatus.HALT_NOTICE, news_id=news_id)

        duplicate_of = self.dedupe.find_duplicate(item, now)
        if duplicate_of is not None:
            news_id = self.db.insert_news(item, thash, NewsStatus.DUPLICATE, duplicate_of=duplicate_of)
            return ProcessResult(status=NewsStatus.DUPLICATE, news_id=news_id)

        kw = self.keywords.match_item(item.title, item.summary)
        if not kw.passed:
            news_id = self.db.insert_news(item, thash, NewsStatus.FILTERED, keyword_hits=kw.hits())
            if not kw.excluded:
                if fetch_body and self.fetch_bodies and item.url and not item.body and hints_at_event(item):
                    try:
                        item.body = await fetch_full_text(self.http, item.url)
                    except httpx.HTTPError as exc:
                        log.info("texte complet indisponible pour %r : %r", item.title, exc)
                self._register_events(item)
            return ProcessResult(status=NewsStatus.FILTERED, news_id=news_id)

        notes: list[str] = []
        # Enregistrée AVANT toute attente : la même nouvelle lue au même moment dans un autre flux est alors reconnue comme doublon
        item.db_id = self.db.insert_news(item, thash, NewsStatus.NEW, keyword_hits=kw.hits())
        async with self._slots:
            if fetch_body and self.fetch_bodies and item.url and not item.body:
                try:
                    item.body = await fetch_full_text(self.http, item.url)
                    self.db.update_news(item.db_id, body=item.body)
                except httpx.HTTPError as exc:
                    notes.append(f"texte complet indisponible : {exc!r}")
            self._register_events(item)
            result = await self.analyze(item, kw)
        result.notes.extend(notes)
        return result

    def _register_events(self, item: NewsItem) -> None:
        if not self.cfg.settings.events.enabled:
            return
        try:
            self.events.register(item)
        except Exception:  # une date mal lue ne doit pas empêcher l'alerte principale
            log.exception("événements à venir illisibles dans %r", item.title)

    # ------------------------------------------------------------- analyse
    async def analyze(self, item: NewsItem, kw: KeywordResult | None = None, *, now: datetime | None = None) -> ProcessResult:
        """Étapes 2 et 3 sur une nouvelle déjà enregistrée (item.db_id renseigné)."""
        now = now or self.clock()
        assert item.db_id is not None, "la nouvelle doit être enregistrée avant l'analyse"
        settings = self.cfg.settings
        priority = settings.listing.exchange_priority

        # Étape 2 — extraction (le LLM ne voit que le texte, jamais de données de marché)
        det = parse(item)
        rules = rules_extraction(det, priority)
        text = item.text
        llm_result = None
        if self.llm is not None:
            llm_result = await self.llm.extract(item, text[: settings.extractor.max_chars])
        cat = build_catalyst(
            item,
            det,
            llm_result,
            priority=priority,
            llm_name=self.llm.name if self.llm else None,
            llm_attempted=self.llm is not None,
            rules_confidence=rules.confidence,
        )
        if self.llm is not None and len(text) > settings.extractor.max_chars:
            cat.add_flag(Flag.BODY_TRUNCATED)
        if not item.body:
            cat.add_flag(Flag.BODY_MISSING)
        if item.t_published is None:
            cat.add_flag(Flag.PUBLISHED_TIME_MISSING)
        raw = {
            "rules": rules.model_dump(mode="json"),
            "llm": llm_result.model_dump(mode="json") if llm_result else None,
            "keywords": kw.hits() if kw else [],
            "firmness_hits": det.firmness_hits,
            "event_hits": det.event_hits,
        }
        if cat.rejected:
            self.db.insert_catalyst(item.db_id, cat, raw, now)
            self.db.update_news(item.db_id, status=NewsStatus.REJECTED, error=cat.reject_reason)
            return ProcessResult(status=NewsStatus.REJECTED, news_id=item.db_id, catalyst=cat)

        assert cat.listing is not None
        # Une société à la fois : deux versions (FR et EN) lues au même moment doivent se reconnaître
        lock = self._symbol_locks.setdefault(cat.listing.yahoo_symbol, asyncio.Lock())
        async with lock:
            return await self._score(item, cat, raw, det.issuer_pos, now)

    async def _score(self, item: NewsItem, cat: Catalyst, raw: dict, issuer_pos: int | None, now: datetime) -> ProcessResult:
        assert item.db_id is not None and cat.listing is not None
        settings = self.cfg.settings
        twin = self.dedupe.find_translation(item, cat.listing.yahoo_symbol)
        if twin is not None:  # version FR d'un communiqué EN déjà traité (ou l'inverse) : une seule alerte, une seule mesure
            self.db.update_news(item.db_id, status=NewsStatus.DUPLICATE, duplicate_of=twin)
            return ProcessResult(status=NewsStatus.DUPLICATE, news_id=item.db_id, catalyst=cat)

        # Étape 3 — marché (le moteur quant ne voit que le catalyseur vérifié, jamais le texte)
        md, _ = await asyncio.gather(asyncio.to_thread(self.provider.fetch, cat.listing.yahoo_symbol), self._warm_fx(cat.currency, cat.offer_currency))
        await self._warm_fx(md.quote_currency, md.financial_currency)
        if (halts := self._jobs.get("halts")) is not None:  # liste des halts en cours de lecture : on prend la neuve
            await asyncio.wait([halts], timeout=5)
        if cat.monetary_value and cat.currency:
            rate, source = self.fx.to_usd(cat.currency)
            if rate:
                cat.value_usd = cat.monetary_value * rate
                if source == "static":
                    cat.add_flag(Flag.FX_STATIC)

        check_against_market(cat, md, context=ticker_context(item, issuer_pos))
        quote_ccy = md.quote_currency or ("CAD" if cat.listing.is_canadian else "USD")
        quote_rate, quote_source = self.fx.to_usd(quote_ccy)
        if cat.offer_price_per_share and quote_rate:
            offer_rate, _ = self.fx.to_usd(cat.offer_currency or quote_ccy)
            if offer_rate:
                cat.offer_price_quote_ccy = cat.offer_price_per_share * offer_rate / quote_rate
        catalyst_id = self.db.insert_catalyst(item.db_id, cat, raw, now)
        if cat.rejected:
            self.db.update_news(item.db_id, status=NewsStatus.REJECTED, error=cat.reject_reason)
            return ProcessResult(status=NewsStatus.REJECTED, news_id=item.db_id, catalyst=cat)

        th = self.cfg.thresholds
        features = self._measure(cat, md, item, now)
        snapshot_id = self.db.insert_snapshot(catalyst_id, features)
        score = score_event(cat, features, th, self.cfg.margins, settings.paper)
        score_id = self.db.insert_score(catalyst_id, snapshot_id, score, now)
        self.db.update_news(item.db_id, status=NewsStatus.SCORED)
        self.db.mark_time(item.db_id, "NOTEE", self.clock())
        self.db.insert_outcome_targets(
            score_id,
            cat.listing.yahoo_symbol,
            now,
            features.last_price,
            features.ref_price,
            outcome_targets(now, settings.outcomes.horizons),
        )
        result = ProcessResult(
            status=NewsStatus.SCORED,
            news_id=item.db_id,
            catalyst=cat,
            features=features,
            score=score,
            score_id=score_id,
        )
        good = _TIER_RANK[score.tier] <= _TIER_RANK[self.min_tier]
        if self.quality.enabled:
            good = good and is_big_enough(features.market_cap_usd, features.adv20_usd, self.quality)
        if self.notifier is not None and good:
            result.alerted = await self._alert(item, cat, features, score, score_id)
            if result.alerted and settings.notifier.recheck:
                halted = features.halt.status == HaltStatus.HALTED
                if halted or features.session_state != "OPEN":
                    self._rechecks[score_id] = RecheckItem(
                        news=item, catalyst=cat, catalyst_id=catalyst_id, tier=score.tier,
                        price=features.last_price, was_halted=halted, created=now,
                    )  # fmt: skip
        elif self.notifier is not None and settings.notifier.recheck and arbitrage_pending(cat, features):
            self._rechecks[score_id] = RecheckItem(
                news=item, catalyst=cat, catalyst_id=catalyst_id, tier=score.tier, price=features.last_price,
                was_halted=features.halt.status == HaltStatus.HALTED, created=now, silent=True,
            )  # fmt: skip
        return result

    # ------------------------------------------------------------- mesures de marché
    async def _warm_fx(self, *currencies: str | None) -> None:
        """Le taux vient de Yahoo une fois par heure : lu hors de la boucle, pour ne pas geler la surveillance."""
        for currency in {c for c in currencies if c and c.upper() != "USD"}:
            await asyncio.to_thread(self.fx.to_usd, currency)

    def _measure(self, cat: Catalyst, md: MarketData, item: NewsItem, now: datetime) -> MarketFeatures:
        assert cat.listing is not None
        quote_ccy = md.quote_currency or ("CAD" if cat.listing.is_canadian else "USD")
        quote_rate, quote_source = self.fx.to_usd(quote_ccy)
        revenue_rate, _ = self.fx.to_usd(md.financial_currency or quote_ccy)
        th = self.cfg.thresholds
        return build_features(
            md,
            t_published=item.t_published,
            now=now,
            halt=self.halts.status(cat.listing, now),
            fx_rate=quote_rate,
            fx_source=quote_source,
            revenue_fx_rate=revenue_rate,
            atr_period=th.risk.atr_period,
            rvol_min_minutes=th.rvol.min_minutes_since_open,
            rvol_min_sessions=th.rvol.min_history_sessions,
            ext_min_dollar_volume=th.rvol.ext_min_dollar_volume,
        )

    def _spawn(self, coro) -> None:  # noqa: ANN001
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    # ------------------------------------------------------------- alertes
    def _wants_analysis(self, score: ScoreResult) -> bool:
        cfg = self.cfg.settings.analyst
        return self.analyst is not None and _TIER_RANK[score.tier] <= _TIER_RANK[Tier(cfg.min_tier)]

    async def _alert(
        self, item: NewsItem, cat: Catalyst, feat: MarketFeatures, score: ScoreResult, score_id: int
    ) -> bool:
        assert self.notifier is not None
        wants_analysis = self._wants_analysis(score)
        if self.quality.enabled:  # valider prend jusqu'à quelques minutes : la surveillance continue pendant ce temps
            self._spawn(self._verify_then_alert(item, cat, feat, score, score_id, wants_analysis))
            return False
        return await self._send_alert(item, cat, feat, score, score_id, wants_analysis)

    def _log_held(self, item: NewsItem, score: ScoreResult, score_id: int, reason: str) -> None:
        assert self.notifier is not None
        log.info("alerte retenue (%s) : %s", reason, item.title[:80])
        self.db.insert_alert(
            score_id=score_id, news_id=item.db_id, kind="held", tier=score.tier.value, channel=self.notifier.channel, t_alert=self.clock(),
            latency_seconds=None, delivered=False, error=reason[:500], payload=None,
        )  # fmt: skip

    async def _ask_ai(self, call, title: str, timeout: float | None = None):  # noqa: ANN001, ANN202
        try:
            return await asyncio.wait_for(call, timeout or self.quality.ai_timeout_seconds)
        except TimeoutError:
            log.warning("IA trop lente pour %r", title)
        except Exception:
            log.exception("IA en échec pour %r", title)
        return None

    async def _verify_then_alert(
        self, item: NewsItem, cat: Catalyst, feat: MarketFeatures, score: ScoreResult, score_id: int, wants_analysis: bool
    ) -> None:
        """Seule une information confirmée part en direct ; une information incertaine attend la liste du soir, étiquetée."""
        q = self.quality
        verdict: FastVerdict | None = None
        try:
            check = None
            if q.fast_lane and q.ai_fact_check and self.analyst is not None and feat.session_state == "OPEN":
                check, verdict = await self._verify_fast(item, cat, feat, score)
            if check is None:
                check = await self.verify(item, cat)
        except Exception:
            log.exception("validation en échec pour %r", item.title)
            self._log_held(item, score, score_id, "validation impossible")
            return
        if check.state != "CONFIRMEE":
            self._log_held(item, score, score_id, f"{check.state} : " + " ; ".join(check.problems()))
            return
        self.db.mark_time(item.db_id, "VALIDEE_RAPIDE" if verdict is not None else "VALIDEE", self.clock())
        gate = wants_analysis and q.ai_gate and score.tier != Tier.A
        if verdict is not None:
            if gate and verdict.bruit:
                self._log_held(item, score, score_id, f"sans intérêt selon l'IA : {verdict.raison}")
                return
            if score_id is not None:
                self.db.save_decision(score_id, verdict.decision().model_dump_json(), feat.last_price, self.clock())
        result: WorkflowResult | None = None
        if gate and verdict is None:
            assert self.analyst is not None
            result = await self._ask_ai(self.analyst.analyze(item, cat, feat, score), item.title)
            if result is not None and (result.stopped_by_filter or (result.analysis is not None and result.analysis.avis == "IGNORER")):
                why = result.analysis.avis_raison if result.analysis else (result.triage.raison if result.triage else "")
                self._log_held(item, score, score_id, f"sans intérêt selon l'IA : {why}")
                return
        later = wants_analysis and result is None and (verdict is not None or not gate)
        if not await self._send_alert(item, cat, feat, score, score_id, wants_analysis=later, check=check):
            return
        if result is not None:
            await self._post_analysis(item, cat, score, score_id, result)
        halted = feat.halt.status == HaltStatus.HALTED
        if self.cfg.settings.notifier.recheck and (halted or feat.session_state != "OPEN"):
            row = self.db.query("SELECT catalyst_id FROM scores WHERE id = ?", (score_id,))
            if row:
                self._rechecks[score_id] = RecheckItem(
                    news=item, catalyst=cat, catalyst_id=row[0]["catalyst_id"], tier=score.tier, price=feat.last_price, was_halted=halted,
                    created=self.clock(),
                )  # fmt: skip

    async def _verify_fast(
        self, item: NewsItem, cat: Catalyst, feat: MarketFeatures, score: ScoreResult
    ) -> tuple[Verification | None, FastVerdict | None]:
        """Mêmes contrôles que `verify`, mais en même temps, et avec la décision dans la même réponse. (None, None) = IA trop lente."""
        from catalyst.analyst.agents import build_facts

        assert self.analyst is not None
        q = self.quality
        check = verify_news(item, cat, self.db, max_age_hours=q.max_news_age_hours, recycled_days=q.recycled_days)
        verdict: FastVerdict | None = None
        if check.state != "REJETEE":
            claims = news_claims(cat)
            facts = {
                "maintenant": {"heure_utc": iso(self.clock()), "prix": feat.last_price, "devise": feat.quote_currency, "cloture_precedente": feat.prev_close},
                "mesures_du_bot": build_facts(item, cat, feat, score),
            }  # fmt: skip
            press = asyncio.create_task(self._seen_in_press(item, cat))
            filing = asyncio.create_task(self._find_filing(item, cat, check)) if q.second_source else None
            try:
                call = self.analyst.fast_check(claims, facts, item.text)
                verdict = await self._ask_ai(call, item.title, q.fast_timeout_seconds)
                if verdict is None:
                    return None, None
                apply_fact_check(check, claims, verdict, item.text, cat.monetary_value)
                await asyncio.wait([press], timeout=PRESS_GRACE_SECONDS)
                if press.done() and (earlier := press.result()):
                    check.add("nouveauté", "FAIL", f"déjà dans la presse le {earlier[:10]}")
            finally:  # le dépôt SEC ne fait qu'ajouter une deuxième source : on ne l'attend pas
                for task in (press, filing):
                    if task is not None:
                        task.cancel()
                await asyncio.gather(*(t for t in (press, filing) if t is not None), return_exceptions=True)
        self.db.save_verification(f"news:{item.db_id}", check.model_dump_json(), self.clock())
        return check, verdict

    async def verify(self, item: NewsItem, cat: Catalyst) -> Verification:
        """Contrôles gratuits d'abord, puis deuxième source, puis relecture par l'IA. Le résultat est gardé pour la liste du soir."""
        q = self.quality
        check = verify_news(item, cat, self.db, max_age_hours=q.max_news_age_hours, recycled_days=q.recycled_days)
        if check.state != "REJETEE":
            earlier = await self._seen_in_press(item, cat)
            if earlier:
                check.add("nouveauté", "FAIL", f"déjà dans la presse le {earlier[:10]}")
        if check.state != "REJETEE" and q.second_source:
            await self._find_filing(item, cat, check)
        if check.state != "REJETEE" and q.ai_fact_check and self.analyst is not None:
            claims = news_claims(cat)
            answer = await self._ask_ai(self.analyst.check_facts(claims, item.text), item.title)
            apply_fact_check(check, claims, answer, item.text, cat.monetary_value)
        self.db.save_verification(f"news:{item.db_id}", check.model_dump_json(), self.clock())
        return check

    async def _seen_in_press(self, item: NewsItem, cat: Catalyst) -> str | None:
        assert cat.listing is not None and item.t_published is not None
        words = " ".join(normalize_ws(item.title).split()[:12]).replace('"', "")
        params = {"q": f"{words} when:1y", "hl": "en-US", "gl": "US", "ceid": "US:en"}
        try:
            resp = await self.http.get("https://news.google.com/rss/search", params=params, follow_redirects=True)
            resp.raise_for_status()
        except httpx.HTTPError as exc:  # source en panne : les autres contrôles restent
            log.info("recherche d'une annonce antérieure impossible : %r", exc)
            return None
        return recycled_in_press(item.title, item.t_published, parse_headlines(resp.content))

    async def _find_filing(self, item: NewsItem, cat: Catalyst, check: Verification) -> None:
        """Dépôt SEC de la même annonce. Absence normale : une société a quatre jours ouvrables pour déposer."""
        assert cat.listing is not None and item.t_published is not None
        if cat.listing.is_canadian:
            return
        try:
            for form in ("8-K", "6-K"):
                for filing in (await self.edgar.recent_filings(cat.listing.symbol, item.t_published - timedelta(days=1), form=form))[:3]:
                    for url in await self.edgar.documents(filing.url) if filing.url else []:
                        if same_announcement(item.title, cat.monetary_value, await self.edgar.text(url)):
                            check.second_source, check.second_source_url = f"dépôt {filing.form} à la SEC", url
                            return
        except httpx.HTTPError as exc:
            log.info("deuxième source SEC indisponible pour %s : %r", cat.listing.symbol, exc)

    async def _send_alert(
        self, item: NewsItem, cat: Catalyst, feat: MarketFeatures, score: ScoreResult, score_id: int, wants_analysis: bool,
        check: Verification | None = None,
    ) -> bool:  # fmt: skip
        assert self.notifier is not None
        t_alert = self.clock()
        origin = item.t_published or item.t_seen
        latency = (t_alert - origin).total_seconds()
        messages = build_alert_messages(
            item, cat, feat, score, latency_seconds=latency, score_id=score_id, analyst_pending=wants_analysis
        )
        if check is not None:
            messages[0]["content"] = f"{messages[0]['content']}\n{check.line()}"[:2000]
        ok, err = await self.notifier.send(messages)
        if ok:
            self.db.mark_time(item.db_id, "ALERTEE", self.clock())
        if not ok:
            log.warning("alerte non livrée (%s) : %s", self.notifier.channel, err)
        self.db.insert_alert(
            score_id=score_id,
            news_id=item.db_id,
            kind="catalyst",
            tier=score.tier.value,
            channel=self.notifier.channel,
            t_alert=t_alert,
            latency_seconds=latency,
            delivered=ok,
            error=err,
            payload=messages[0],
        )
        if feat.halt.status == HaltStatus.HALTED:
            log.info("alerte %s envoyée PENDANT le halt", cat.listing.yahoo_symbol if cat.listing else "?")
        if ok and wants_analysis:
            # L'alerte part tout de suite ; l'analyse IA (3 agents, limites de débit respectées) suit dans un message séparé.
            if len(self._background) >= self.cfg.settings.analyst.max_pending:
                log.warning("analyse IA ignorée pour %s : %d analyses déjà en attente", cat.listing.yahoo_symbol if cat.listing else "?", len(self._background))
            else:
                task = asyncio.create_task(self._send_analysis(item, cat, feat, score, score_id))
                self._background.add(task)
                task.add_done_callback(self._background.discard)
        return ok

    async def _send_analysis(
        self, item: NewsItem, cat: Catalyst, feat: MarketFeatures, score: ScoreResult, score_id: int
    ) -> None:
        assert self.analyst is not None and self.notifier is not None
        try:
            result = await self.analyst.analyze(item, cat, feat, score)
        except Exception:  # l'analyse est un bonus : elle ne doit jamais casser la boucle
            log.exception("analyse IA en échec pour %r", item.title)
            return
        if result is None:
            log.warning("analyse IA indisponible pour %s (aucun fournisseur n'a répondu)", cat.listing.yahoo_symbol if cat.listing else "?")
            self.db.insert_alert(
                score_id=score_id, news_id=item.db_id, kind="analysis_failed", tier=score.tier.value, channel=self.notifier.channel,
                t_alert=self.clock(), latency_seconds=None, delivered=False, error="aucun fournisseur disponible", payload=None,
            )  # fmt: skip
            return
        await self._post_analysis(item, cat, score, score_id, result)

    async def _post_analysis(self, item: NewsItem, cat: Catalyst, score: ScoreResult, score_id: int, result: WorkflowResult) -> None:
        assert self.notifier is not None
        if result.analysis is not None:
            messages = build_analysis_message(cat, score, result)
        elif result.triage is not None and result.stopped_by_filter:
            messages = build_triage_message(cat, score, result)
        else:
            log.warning("analyse IA incomplète pour %s : %s", cat.listing.yahoo_symbol if cat.listing else "?", [s.note for s in result.stages if not s.ok])
            return
        ok, err = await self.notifier.send(messages)
        self.db.insert_alert(
            score_id=score_id, news_id=item.db_id, kind="analysis" if result.analysis else "triage", tier=score.tier.value,
            channel=self.notifier.channel, t_alert=self.clock(), latency_seconds=None, delivered=ok, error=err,
            payload=result.model_dump(mode="json"),
        )  # fmt: skip

    # ------------------------------------------------------------- suivi (réouverture / ouverture)
    def _recheck_due(self, item: RecheckItem, now: datetime) -> bool:
        cfg = self.cfg.settings.notifier
        assert item.catalyst.listing is not None
        state, minutes = session_state(now, market_of(item.catalyst.listing.yahoo_symbol))
        if item.was_halted:
            assert item.catalyst.listing is not None
            if self.halts.status(item.catalyst.listing, now).status == HaltStatus.HALTED:
                item.resumed_seen_at = None
                return False  # toujours suspendu
            if state == "CLOSED":
                return False
            # Halt levé (même en pré/après-marché : PYPD a repris à 16 h 20) : quelques minutes pour les premiers échanges
            if item.resumed_seen_at is None:
                item.resumed_seen_at = now
            return now - item.resumed_seen_at >= timedelta(minutes=RESUME_SETTLE_MINUTES)
        if state != "OPEN":
            return False
        return minutes is not None and minutes >= cfg.recheck_after_open_minutes

    async def run_rechecks(self, now: datetime | None = None) -> int:
        now = now or self.clock()
        max_age = timedelta(hours=self.cfg.settings.notifier.recheck_max_age_hours)
        done = 0
        for score_id, item in list(self._rechecks.items()):
            if now - item.created > max_age:
                self._rechecks.pop(score_id, None)
                continue
            if not self._recheck_due(item, now):
                continue
            self._rechecks.pop(score_id, None)
            await self._recheck(item, now)
            done += 1
        return done

    async def _recheck(self, item: RecheckItem, now: datetime) -> None:
        cat = item.catalyst
        assert cat.listing is not None
        md = await asyncio.to_thread(self.provider.fetch, cat.listing.yahoo_symbol)
        feat = self._measure(cat, md, item.news, now)
        settings = self.cfg.settings
        score = score_event(cat, feat, self.cfg.thresholds, self.cfg.margins, settings.paper)
        snapshot_id = self.db.insert_snapshot(item.catalyst_id, feat)
        # origin « recheck » : n'entre pas dans le rejeu des seuils (seul le score live compte)
        score_id = self.db.insert_score(item.catalyst_id, snapshot_id, score, now, origin="recheck")
        if self.notifier is None:
            return
        if item.silent:
            # Pas d'alerte à la publication : on n'écrit que si le suivi atteint le niveau minimal (ex. arbitrage mesurable)
            big = not self.quality.enabled or is_big_enough(feat.market_cap_usd, feat.adv20_usd, self.quality)
            if _TIER_RANK[score.tier] <= _TIER_RANK[self.min_tier] and big:
                await self._alert(item.news, cat, feat, score, score_id)
                log.info("suivi silencieux %s : niveau %s atteint, alerte transmise", cat.listing.yahoo_symbol, score.tier.value)
            return
        if self.quality.enabled and score.tier == item.tier and Flag.MARKET_DISAGREES not in score.flags:
            return  # rien de neuf : pas de deuxième message
        messages = build_alert_messages(
            item.news, cat, feat, score, latency_seconds=None, score_id=score_id, followup_of=(item.tier, item.price)
        )
        ok, err = await self.notifier.send(messages)
        self.db.insert_alert(
            score_id=score_id, news_id=item.news.db_id, kind="recheck", tier=score.tier.value, channel=self.notifier.channel,
            t_alert=self.clock(), latency_seconds=None, delivered=ok, error=err, payload=messages[0],
        )  # fmt: skip
        log.info("suivi %s : niveau %s → %s", cat.listing.yahoo_symbol, item.tier.value, score.tier.value)

    # ------------------------------------------------------------- pré-alerte halt (Canada)
    async def _ca_halt_prealert(self, symbol: str, at: datetime, news_id: int | None) -> None:
        """Avis CIRO « Trading Halt » sur une petite capitalisation : souvent quelques minutes AVANT le communiqué."""
        from catalyst.market.yf import resolve_canadian_symbol

        assert self.notifier is not None
        cfg = self.cfg.settings.notifier
        if self.clock() - at > timedelta(minutes=20):  # avis ancien (ex. au démarrage du bot)
            return
        try:
            yahoo = await asyncio.to_thread(resolve_canadian_symbol, symbol)
            if yahoo is None:
                return
            md = await asyncio.to_thread(self.provider.fetch, yahoo)
        except Exception as exc:  # noqa: BLE001
            log.warning("pré-alerte halt CIRO %s : données de marché indisponibles (%r)", symbol, exc)
            return
        rate, _ = self.fx.to_usd(md.quote_currency or "CAD")
        mcap_usd = md.market_cap * rate if md.market_cap and rate else None
        if mcap_usd is None or mcap_usd > cfg.ca_halt_max_mcap_usd:
            return
        daily = md.daily_bars()[-20:]
        adv_usd = (sum(b.v * b.c for b in daily) / len(daily)) * (rate or 1) if daily else None
        if self.quality.enabled and not is_big_enough(mcap_usd, adv_usd, self.quality):
            return
        messages = build_us_halt_message(yahoo, None, fmt_time_et(at), mcap_usd, md.last_price, adv_usd, regulator="CIRO")
        ok, err = await self.notifier.send(messages)
        self.db.insert_alert(
            score_id=None, news_id=news_id, kind="halt_ca", tier=None, channel=self.notifier.channel, t_alert=self.clock(),
            latency_seconds=(self.clock() - at).total_seconds(), delivered=ok, error=err, payload=messages[0],
        )  # fmt: skip
        log.info("pré-alerte halt CIRO %s (cap %.0f M$)", yahoo, mcap_usd / 1e6)

    # ------------------------------------------------------------- scanner de marché
    async def maybe_scan(self, now: datetime | None = None) -> int:
        """Toutes les N minutes en séance : fortes hausses du jour croisées avec les nouvelles lues (voir market/scanner.py)."""
        cfg = self.cfg.settings.scanner
        if not cfg.enabled:
            return 0
        now = now or self.clock()
        if self._last_scan is not None and (now - self._last_scan).total_seconds() < cfg.interval_minutes * 60:
            return 0
        regions = []
        for region, market in (("us", "US"), ("ca", "CA")):
            state, minutes = session_state(now, market)
            if region in cfg.regions and state == "OPEN" and minutes is not None and minutes >= cfg.min_minutes_after_open:
                regions.append(region)
        if not regions:
            return 0
        self._last_scan = now
        day = now.astimezone(ET).date().isoformat()
        since = now - timedelta(hours=cfg.news_window_hours)
        news_rows = [dict(r) for r in self.db.news_since(since)]
        cat_symbols = self.db.catalyst_symbols_since(since)
        alerted = self.db.query("SELECT COUNT(*) n FROM movers WHERE day = ? AND alerted = 1", (day,))[0]["n"]
        edgar_budget, sent = 25, 0
        for region in regions:
            r = cfg.regions[region]
            th = ScannerThresholds(r.min_change_pct, r.min_rvol, r.min_price, r.min_dollar_volume, r.min_market_cap)
            res = await asyncio.to_thread(fetch_movers, region, th)
            if res.errors:
                log.warning("scanner %s indisponible : %s", region, "; ".join(res.errors))
            for mover in res.movers:
                if self.db.mover_seen(day, mover.symbol):
                    continue
                news = match_news(news_rows, mover, cat_symbols)
                filing, explanation_only = None, None
                if news is None and region == "us" and cfg.edgar_lookup and edgar_budget > 0:
                    edgar_budget -= 1
                    filings = await self.edgar.recent_filings(mover.base_ticker, since, form="8-K")
                    if not filings:  # émetteurs étrangers (sociétés chinoises, israéliennes…) : formulaire 6-K
                        filings = await self.edgar.recent_filings(mover.base_ticker, since, form="6-K")
                    filing = next((f for f in filings if f.material), None)
                    if filing is None and filings:  # dépôt de routine : noté pour le bilan, pas une raison d'alerter
                        explanation_only = f"{filings[0].label()} (dépôt de routine, contenu non lu)"
                explanation = news["title"] if news else (filing.label() if filing else explanation_only)
                ok = False
                already = news is not None and self.db.query(
                    "SELECT 1 FROM alerts WHERE news_id = ? AND kind = 'catalyst' AND delivered = 1 LIMIT 1", (news["id"],)
                )
                live = self.quality.live_movers or not self.quality.enabled
                if live and (news is not None or filing is not None) and not already and alerted < cfg.max_alerts_per_day and self.notifier:
                    messages = build_mover_message(
                        mover, news, filing, status_label=self._news_status_label(news),
                        name_ok=news is None or name_matches(mover, news["title"]),
                    )  # fmt: skip
                    ok, err = await self.notifier.send(messages)
                    self.db.insert_alert(
                        score_id=None, news_id=news["id"] if news else None, kind="mover", tier="B", channel=self.notifier.channel,
                        t_alert=self.clock(), latency_seconds=None, delivered=ok, error=err, payload=messages[0],
                    )  # fmt: skip
                    alerted += int(ok)
                    sent += int(ok)
                self.db.insert_mover(day, mover, now, news["id"] if news else None, explanation, ok)
        return sent

    def _news_status_label(self, news: dict | None) -> str | None:
        from catalyst.notify.discord import MOVER_STATUS_LABELS

        if news is None:
            return None
        status = news.get("status") or ""
        if status == "SCORED":
            rows = self.db.query(
                "SELECT s.tier FROM scores s JOIN catalysts c ON c.id = s.catalyst_id WHERE c.news_id = ? ORDER BY s.id LIMIT 1",
                (news["id"],),
            )
            return f"notée {rows[0]['tier']}" if rows else "notée"
        return MOVER_STATUS_LABELS.get(status, status.lower() or None)

    # ------------------------------------------------------------- pré-alertes halt (US)
    async def _us_halt_prealerts(self) -> None:
        cfg = self.cfg.settings.notifier
        if not cfg.us_halt_alerts or self.notifier is None:
            return
        now = self.clock()
        for symbol, info in self.halts.current_us(now).items():
            if (info.reason or "") not in cfg.us_halt_reasons or info.since is None:
                continue
            key = (symbol, info.since.isoformat())
            if key in self._us_halts_alerted:
                continue
            self._us_halts_alerted.add(key)
            if now - info.since > timedelta(minutes=20):  # halt ancien (ex. au démarrage du bot) : pas de pré-alerte
                continue
            try:
                md = await asyncio.to_thread(self.provider.fetch, symbol.replace(".", "-"))
            except Exception as exc:  # noqa: BLE001
                log.warning("pré-alerte halt %s : données de marché indisponibles (%r)", symbol, exc)
                continue
            rate, _ = self.fx.to_usd(md.quote_currency or "USD")
            mcap_usd = md.market_cap * rate if md.market_cap and rate else None
            if mcap_usd is None or mcap_usd > cfg.us_halt_max_mcap_usd:
                continue
            daily = md.daily_bars()[-20:]
            adv_usd = (sum(b.v * b.c for b in daily) / len(daily)) * (rate or 1) if daily else None
            if self.quality.enabled and not is_big_enough(mcap_usd, adv_usd, self.quality):
                continue
            messages = build_us_halt_message(symbol, info.reason, fmt_time_et(info.since), mcap_usd, md.last_price, adv_usd)
            ok, err = await self.notifier.send(messages)
            self.db.insert_alert(
                score_id=None, news_id=None, kind="halt_us", tier=None, channel=self.notifier.channel,
                t_alert=self.clock(), latency_seconds=(self.clock() - info.since).total_seconds(), delivered=ok,
                error=err, payload=messages[0],
            )  # fmt: skip
            log.info("pré-alerte halt %s (%s, cap %.0f M$)", symbol, info.reason, mcap_usd / 1e6)


def arbitrage_pending(cat: Catalyst, feat: MarketFeatures) -> bool:
    """Rachat signé avec prix offert, publié hors séance (ou pendant un halt) : l'écart se mesure à la reprise."""
    if not cat.offer_price_quote_ccy or cat.event_type not in (EventType.TAKEOVER_TARGET, EventType.MERGER, EventType.SHAREHOLDER_VOTE):
        return False
    firm = cat.firmness == Firmness.DEFINITIVE or cat.event_type == EventType.SHAREHOLDER_VOTE
    return firm and (feat.session_state != "OPEN" or feat.halt.status == HaltStatus.HALTED)
