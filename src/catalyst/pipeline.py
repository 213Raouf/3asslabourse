"""Orchestrateur asynchrone : ingestion -> extraction vérifiée -> quant -> alerte, tout journalisé.

Entonnoir de coûts : chaque étape coûteuse (texte complet, LLM, données de marché) n'est
exécutée que pour les nouvelles qui ont passé l'étape gratuite précédente.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from datetime import timedelta, datetime

import httpx

from catalyst.config import AppConfig
from catalyst.extract.deterministic import parse, rules_extraction
from catalyst.extract.llm import LLMExtractor
from catalyst.extract.validate import build_catalyst, check_against_market
from catalyst.ingest.dedupe import Deduplicator
from catalyst.ingest.keywords import KeywordFilter, KeywordResult
from catalyst.ingest.rss import FeedPoller, fetch_full_text
from catalyst.market.base import MarketDataProvider
from catalyst.market.fx import FxRates
from catalyst.market.halts import HaltRegistry, parse_halt_notice
from catalyst.models import (
    Catalyst,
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
    build_triage_message,
    build_halt_message,
    build_us_halt_message,
)
from catalyst.notify.format import fmt_time_et
from catalyst.outcomes.tracker import OutcomeTracker, outcome_targets
from catalyst.quant.features import build_features
from catalyst.quant.score import score_event
from catalyst.store.db import Database
from catalyst.textutil import title_hash
from catalyst.timeutil import session_state, utcnow

if TYPE_CHECKING:
    from catalyst.analyst.agents import AnalystWorkflow

log = logging.getLogger(__name__)

RESUME_SETTLE_MINUTES = 5  # après la levée d'un halt, attendre les premières transactions avant le suivi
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
        self.dedupe = Deduplicator(db)
        self.halts = HaltRegistry(db)
        self.poller = FeedPoller(http, cfg.sources.request_timeout_seconds)
        self.tracker = OutcomeTracker(db, provider)
        self.min_tier = Tier(cfg.settings.notifier.min_tier)

    # ------------------------------------------------------------------ boucle
    async def poll_once(self) -> dict[str, int]:
        feeds = [f for f in self.cfg.sources.feeds if f.enabled and f.url]
        batches = await asyncio.gather(*(self.poller.poll(f) for f in feeds))
        halts = self.cfg.sources.halts
        if halts.enabled and halts.nasdaq_rss:
            if await self.halts.refresh_us(self.http, halts.nasdaq_rss):
                await self._us_halt_prealerts()
        stats: dict[str, int] = {}
        items = sorted((i for batch in batches for i in batch), key=lambda i: i.t_published or i.t_seen)
        max_age = self.cfg.sources.max_item_age_hours
        if max_age > 0:
            cutoff = self.clock() - timedelta(hours=max_age)
            items = [i for i in items if i.t_published is None or i.t_published >= cutoff]
        fetch_by_feed = {f.name: f.fetch_full_text for f in feeds}
        for item in items:
            try:
                result = await self.process(item, fetch_body=fetch_by_feed.get(item.source, True))
            except Exception:  # une nouvelle mal formée ne doit jamais arrêter la boucle
                log.exception("erreur sur %r", item.title)
                stats["ERROR"] = stats.get("ERROR", 0) + 1
                continue
            stats[result.status] = stats.get(result.status, 0) + 1
        if self._rechecks:
            try:
                await self.run_rechecks()
            except Exception:  # un suivi raté ne doit jamais arrêter la boucle
                log.exception("erreur pendant le suivi des alertes")
        return stats

    async def drain(self) -> None:
        """Attend la fin des tâches de fond (analyses IA) : utile pour « run --once » et « inject »."""
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)

    async def run_forever(self) -> None:
        interval = self.cfg.sources.poll_interval_seconds
        track_every = self.cfg.settings.outcomes.track_interval_minutes * 60
        last_track = 0.0
        loop = asyncio.get_running_loop()
        while True:
            started = loop.time()
            stats = await self.poll_once()
            if any(k != "SKIPPED" for k in stats):
                log.info("cycle : %s", stats)
            if loop.time() - last_track >= track_every:
                done = await self.tracker.run_once()
                if done:
                    log.info("résultats mesurés : %d", done)
                last_track = loop.time()
            await asyncio.sleep(max(1.0, interval - (loop.time() - started)))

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
            return ProcessResult(status=NewsStatus.HALT_NOTICE, news_id=news_id)

        duplicate_of = self.dedupe.find_duplicate(item, now)
        if duplicate_of is not None:
            news_id = self.db.insert_news(item, thash, NewsStatus.DUPLICATE, duplicate_of=duplicate_of)
            return ProcessResult(status=NewsStatus.DUPLICATE, news_id=news_id)

        kw = self.keywords.match(f"{item.title}\n{item.summary}")
        if not kw.passed:
            news_id = self.db.insert_news(item, thash, NewsStatus.FILTERED, keyword_hits=kw.hits())
            return ProcessResult(status=NewsStatus.FILTERED, news_id=news_id)

        notes: list[str] = []
        if fetch_body and self.fetch_bodies and item.url and not item.body:
            try:
                item.body = await fetch_full_text(self.http, item.url)
            except httpx.HTTPError as exc:
                notes.append(f"texte complet indisponible : {exc!r}")
        item.db_id = self.db.insert_news(item, thash, NewsStatus.NEW, keyword_hits=kw.hits())
        result = await self.analyze(item, kw, now=now)
        result.notes.extend(notes)
        return result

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

        if cat.monetary_value and cat.currency:
            rate, source = self.fx.to_usd(cat.currency)
            if rate:
                cat.value_usd = cat.monetary_value * rate
                if source == "static":
                    cat.add_flag(Flag.FX_STATIC)

        # Étape 3 — marché (le moteur quant ne voit que le catalyseur vérifié, jamais le texte)
        assert cat.listing is not None
        md = await asyncio.to_thread(self.provider.fetch, cat.listing.yahoo_symbol)
        check_against_market(cat, md)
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
        if self.notifier is not None and _TIER_RANK[score.tier] <= _TIER_RANK[self.min_tier]:
            result.alerted = await self._alert(item, cat, features, score, score_id)
            if result.alerted and settings.notifier.recheck:
                halted = features.halt.status == HaltStatus.HALTED
                if halted or features.session_state != "OPEN":
                    self._rechecks[score_id] = RecheckItem(
                        news=item, catalyst=cat, catalyst_id=catalyst_id, tier=score.tier,
                        price=features.last_price, was_halted=halted, created=now,
                    )  # fmt: skip
        return result

    # ------------------------------------------------------------- mesures de marché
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

    # ------------------------------------------------------------- alertes
    def _wants_analysis(self, score: ScoreResult) -> bool:
        cfg = self.cfg.settings.analyst
        return self.analyst is not None and _TIER_RANK[score.tier] <= _TIER_RANK[Tier(cfg.min_tier)]

    async def _alert(
        self, item: NewsItem, cat: Catalyst, feat: MarketFeatures, score: ScoreResult, score_id: int
    ) -> bool:
        assert self.notifier is not None
        t_alert = self.clock()
        origin = item.t_published or item.t_seen
        latency = (t_alert - origin).total_seconds()
        wants_analysis = self._wants_analysis(score)
        messages = build_alert_messages(
            item, cat, feat, score, latency_seconds=latency, score_id=score_id, analyst_pending=wants_analysis
        )
        ok, err = await self.notifier.send(messages)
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
        state, minutes = session_state(now)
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
        messages = build_alert_messages(
            item.news, cat, feat, score, latency_seconds=None, score_id=score_id, followup_of=(item.tier, item.price)
        )
        ok, err = await self.notifier.send(messages)
        self.db.insert_alert(
            score_id=score_id, news_id=item.news.db_id, kind="recheck", tier=score.tier.value, channel=self.notifier.channel,
            t_alert=self.clock(), latency_seconds=None, delivered=ok, error=err, payload=messages[0],
        )  # fmt: skip
        log.info("suivi %s : niveau %s → %s", cat.listing.yahoo_symbol, item.tier.value, score.tier.value)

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
            messages = build_us_halt_message(symbol, info.reason, fmt_time_et(info.since), mcap_usd, md.last_price, adv_usd)
            ok, err = await self.notifier.send(messages)
            self.db.insert_alert(
                score_id=None, news_id=None, kind="halt_us", tier=None, channel=self.notifier.channel,
                t_alert=self.clock(), latency_seconds=(self.clock() - info.since).total_seconds(), delivered=ok,
                error=err, payload=messages[0],
            )  # fmt: skip
            log.info("pré-alerte halt %s (%s, cap %.0f M$)", symbol, info.reason, mcap_usd / 1e6)
