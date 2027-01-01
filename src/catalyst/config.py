"""Chargement de la configuration (config/*.yaml) dans des modèles validés.

Les secrets (webhook Discord, clés API) ne sont JAMAIS dans les YAML : variables d'environnement.
"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from catalyst.events.extract import EventKind
from catalyst.models import EventType, Firmness, SourceTier


class FeedConfig(BaseModel):
    name: str
    url: str = ""
    enabled: bool = True
    tier: SourceTier = SourceTier.OFFICIAL_WIRE
    fetch_full_text: bool = True
    poll_seconds: float | None = None  # rythme propre à ce flux ; sinon poll_interval_seconds
    # Empreinte TLS d'un vrai navigateur (curl_cffi) : requis pour les hôtes derrière un filtre anti-bot (Newsfile).
    impersonate: bool = False


class HaltsConfig(BaseModel):
    nasdaq_rss: str | None = None
    enabled: bool = True


class SourcesConfig(BaseModel):
    poll_interval_seconds: int = 45
    request_timeout_seconds: float = 15.0
    user_agent: str = "catalyst-radar/0.1"
    # Ignore les nouvelles publiées il y a plus de N heures (historique des flux au démarrage). 0 = désactivé.
    max_item_age_hours: float = 0.0
    feeds: list[FeedConfig] = Field(default_factory=list)
    halts: HaltsConfig = Field(default_factory=HaltsConfig)
    benzinga_stream: bool = True  # flux en direct d'Alpaca : seulement si ses clés sont dans .env (voir ingest/stream.py)


class KeywordConfig(BaseModel):
    triggers: list[str] = Field(default_factory=list)
    dilution: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    # Caractères du résumé RSS lus par le filtre (même fenêtre pour tous les fils ; 0 = tout le résumé).
    summary_chars: int = 600


class ExtractorConfig(BaseModel):
    kind: str = "rules"  # rules | anthropic | ollama
    anthropic_model: str = "claude-haiku-5-5"
    anthropic_effort: str = "low"
    ollama_model: str = "qwen2.5:7b-instruct"
    max_chars: int = 30000


class NotifierConfig(BaseModel):
    kind: str = "discord"  # discord | console
    min_tier: str = "B"
    notify_halts: bool = False  # avis CIRO (Canada) : un message par halt
    # Pré-alerte sur les halts US (flux Nasdaq Trader) : souvent quelques minutes AVANT le communiqué.
    us_halt_alerts: bool = True
    us_halt_reasons: list[str] = Field(default_factory=lambda: ["T1", "T2", "T12", "H10"])
    us_halt_max_mcap_usd: float = 300e6
    # Message de suivi quand une alerte arrivée hors séance ou pendant un halt peut enfin être mesurée.
    recheck: bool = True
    recheck_after_open_minutes: float = 6.0
    recheck_max_age_hours: float = 20.0
    # Message au démarrage + bilan de la journée après la clôture (jours de semaine) : un bilan absent = bot arrêté.
    startup_message: bool = True
    daily_digest: bool = True
    digest_after_minutes_et: int = 16 * 60 + 15  # 16 h 15 HE
    # Pré-alerte sur les halts CIRO (Canada) d'une petite capitalisation : même logique que pour les halts US.
    ca_halt_alerts: bool = True
    ca_halt_max_mcap_usd: float = 300e6
    # Le bot reprend après une longue pause (veille du PC, réseau coupé) : message Discord avec la durée du trou.
    gap_notice_minutes: float = 10.0


class QualityConfig(BaseModel):
    """Seules les informations validées alertent : voir verify.py et quant/quality.py. `enabled: false` = ancien comportement (tout est envoyé)."""

    enabled: bool = True
    min_market_cap_usd: float = 50e6
    min_dollar_volume_usd: float = 1e6  # échangés par jour
    # Validation (voir verify.py) : source officielle, nouvelle récente et jamais annoncée, bonne société, chiffres du texte
    max_news_age_hours: float = 24.0
    recycled_days: int = 90  # même annonce déjà vue depuis N jours : écartée
    ai_fact_check: bool = True  # l'IA retrouve chaque fait dans le texte ; le code contrôle ses citations
    second_source: bool = True  # cherche un dépôt SEC qui confirme (sociétés américaines)
    ai_gate: bool = True  # l'IA peut ensuite écarter une alerte B sans intérêt
    ai_timeout_seconds: float = 420.0
    # En séance : validation et décision dans un seul appel IA, alerte tout de suite, analyse complète après. Sans réponse à temps,
    # la validation normale prend le relais.
    fast_lane: bool = True
    fast_timeout_seconds: float = 60.0
    live_movers: bool = False  # fortes hausses : dans la liste du soir, pas en direct
    list_size: int = 5
    list_ai: bool = True  # l'IA choisit la liste du soir (un appel par jour)
    min_priority: float = 40.0  # sur 100


class ScannerRegionConfig(BaseModel):
    min_change_pct: float = 8.0
    min_rvol: float = 2.5  # volume du jour ÷ volume moyen d'une séance entière
    min_price: float = 1.0
    min_dollar_volume: float = 2_000_000  # dans la devise de cotation
    min_market_cap: float = 50_000_000


class ScannerConfig(BaseModel):
    """Scanner de marché : fortes hausses du jour croisées avec les nouvelles déjà lues (voir market/scanner.py)."""

    enabled: bool = True
    interval_minutes: float = 5.0
    min_minutes_after_open: float = 15.0  # laisser passer le bruit de l'ouverture
    news_window_hours: float = 20.0  # nouvelles publiées depuis la veille au soir
    max_alerts_per_day: int = 8
    edgar_lookup: bool = True  # titre US sans nouvelle dans nos fils : chercher un 8-K / 6-K déposé à la SEC
    regions: dict[str, ScannerRegionConfig] = Field(
        default_factory=lambda: {
            "us": ScannerRegionConfig(),
            "ca": ScannerRegionConfig(min_price=0.10, min_dollar_volume=300_000, min_market_cap=20_000_000),
        }
    )


class EventsConfig(BaseModel):
    """Radar d'événements à venir (voir events/radar.py)."""

    enabled: bool = True
    check_interval_minutes: float = 15.0
    extract_horizon_days: int = 120  # dates enregistrées jusqu'à N jours d'avance
    alert_horizon_days: int = 45  # 1er message dès que l'événement est à N jours ou moins
    reminder_days: list[int] = Field(default_factory=lambda: [7, 1])
    max_alerts_per_day: int = 5  # nouveaux événements (les rappels ne comptent pas)
    # « Majeur » (hors liste de suivi et dates saisies à la main) : voir events/major.py
    min_market_cap_usd: float = 300e6
    min_dollar_volume_usd: float = 5e6
    min_amount_to_cap: float = 0.05  # montant en jeu ≥ 5 % de la valeur de la société…
    min_amount_usd: float = 1e9  # … ou ≥ 1 G$ dans l'absolu
    regulatory_max_cap_usd: float = 20e9  # au-delà, la décision sur UN produit fait peu bouger le titre
    weekly_agenda: bool = True
    sec_enabled: bool = True
    sec_interval_hours: float = 6.0
    sec_lookback_days: int = 60
    # Contrat ou condition SANS montant : avis de l'IA (fournisseurs de `analyst`) ; sans IA, réaction aux contrats passés
    ai_judge: bool = True
    ai_max_per_day: int = 10
    history_contracts: int = 8  # contrats passés retrouvés et mesurés, sur un an
    history_min_measured: int = 3
    history_min_move_ratio: float = 1.5  # sans IA : réaction médiane ≥ 1,5 × le mouvement quotidien normal = majeur
    market_scan: bool = True  # recherche plein texte dans les 8-K de TOUTES les sociétés américaines
    market_scan_hours: float = 1.0
    market_lookback_days: int = 21  # premier passage
    regulatory_lookback_days: int = 90  # une date FDA est annoncée des mois à l'avance


class ManualEvent(BaseModel):
    symbol: str
    date: date
    kind: EventKind
    title: str
    details: str = ""
    url: str | None = None
    by: bool = False


class EventsFile(BaseModel):
    """config/events.yaml : liste de suivi et dates saisies à la main."""

    watchlist: list[str] = Field(default_factory=list)
    events: list[ManualEvent] = Field(default_factory=list)


class SystemConfig(BaseModel):
    # Windows : empêche la mise en veille automatique tant que `catalyst run` tourne (le 27/11/2026, le PC s'est endormi
    # de 13 h 49 à 19 h 13 : aucune nouvelle lue). Ne bloque pas une veille demandée (capot fermé, bouton).
    keep_awake: bool = True


class RetryConfig(BaseModel):
    """Politique d'attente / nouvelle tentative quand une limite de débit est atteinte (429) ou le service est surchargé."""

    max_attempts: int = 4  # essai initial inclus
    base_delay_seconds: float = 2.0  # attente avant le 1er retry sans indication du serveur (puis x2, avec jitter)
    max_wait_seconds: float = 90.0  # on n'attend jamais plus longtemps qu'une fois ; au-delà on abandonne ce fournisseur
    total_deadline_seconds: float = 300.0  # plafond de durée pour UN appel, attentes comprises


class GeminiConfig(BaseModel):
    """Gemini (Google AI Studio). Clé : GEMINI_API_KEY. Plan gratuit : limites par minute ET par jour, par modèle."""

    enabled: bool = True
    # Limite proactive : on espace nos appels pour rester SOUS la limite par minute (0 = aucune limite proactive).
    # Les limites réelles dépendent du modèle : https://aistudio.google.com/rate-limit
    requests_per_minute: float = 5.0
    max_concurrency: int = 1
    # Grounding with Google Search : PAYANT seulement (indisponible sur le plan gratuit). À passer à true avec la facturation.
    google_search: bool = False
    models: dict[str, str] = Field(
        default_factory=lambda: {"triage": "gemini-3.5-flash-lite", "research": "gemini-3.6-flash", "analyst": "gemini-3.6-flash", "fast": "gemini-3.6-flash"}
    )
    thinking: dict[str, str] = Field(default_factory=lambda: {"triage": "low", "research": "low", "analyst": "medium", "fast": "low"})
    timeout_seconds: float = 120.0


class AnthropicAnalystConfig(BaseModel):
    """Claude (secours ou principal). Clé : ANTHROPIC_API_KEY."""

    enabled: bool = True
    requests_per_minute: float = 0.0
    max_concurrency: int = 2
    web_search: bool = True
    web_search_max_uses: int = 6
    models: dict[str, str] = Field(
        default_factory=lambda: {"triage": "claude-haiku-5-5", "research": "claude-opus-5-5", "analyst": "claude-opus-5-5", "fast": "claude-sonnet-5-6"}
    )
    effort: dict[str, str] = Field(default_factory=lambda: {"triage": "low", "research": "medium", "analyst": "high", "fast": "low"})
    timeout_seconds: float = 240.0


class ClaudeCodeConfig(BaseModel):
    """Claude Code installé et connecté sur ce PC : utilise le forfait Claude, sans clé API. Ignoré s'il n'est pas installé."""

    enabled: bool = True
    command: str = "claude"  # ou le chemin complet
    requests_per_minute: float = 0.0
    max_concurrency: int = 1  # la voie rapide a ses propres places : elle n'attend jamais une analyse en cours
    models: dict[str, str] = Field(default_factory=lambda: {"triage": "haiku", "research": "sonnet", "analyst": "sonnet", "fast": "sonnet"})
    effort: dict[str, str] = Field(default_factory=lambda: {"triage": "low", "research": "low", "analyst": "medium", "fast": "low"})
    timeout_seconds: float = 180.0


class AnalystConfig(BaseModel):
    """Workflow d'analyse IA en 3 agents (filtre -> recherche -> analyste). Ne change JAMAIS le niveau A/B/C."""

    enabled: bool = True
    # Ordre de préférence : le premier fournisseur utilisable est le principal, les suivants servent de secours
    # (quota du jour épuisé, service indisponible après les nouvelles tentatives).
    providers: list[str] = Field(default_factory=lambda: ["claude_code", "gemini", "anthropic"])
    min_tier: str = "B"
    triage: bool = True  # agent 1 : écarte le bruit avant de dépenser les appels coûteux (les alertes A passent toujours)
    research: bool = True  # agent 2 : recherche web (seulement si un fournisseur la propose)
    max_pending: int = 6  # analyses en file d'attente au maximum (au-delà, on saute : l'alerte est déjà envoyée)
    max_tokens: int = 16000
    dossier_timeout_seconds: float = 25.0
    retry: RetryConfig = Field(default_factory=RetryConfig)
    claude_code: ClaudeCodeConfig = Field(default_factory=ClaudeCodeConfig)
    gemini: GeminiConfig = Field(default_factory=GeminiConfig)
    anthropic: AnthropicAnalystConfig = Field(default_factory=AnthropicAnalystConfig)


class MarketConfig(BaseModel):
    provider: str = "yfinance"
    delay_minutes_by_suffix: dict[str, int] = Field(
        default_factory=lambda: {".TO": 15, ".V": 15, ".CN": 15, ".NE": 15, "": 0}
    )

    def delay_for(self, yahoo_symbol: str) -> int:
        for suffix, delay in sorted(self.delay_minutes_by_suffix.items(), key=lambda kv: -len(kv[0])):
            if suffix and yahoo_symbol.upper().endswith(suffix.upper()):
                return delay
        return self.delay_minutes_by_suffix.get("", 0)


class FxConfig(BaseModel):
    static_to_usd: dict[str, float] = Field(default_factory=lambda: {"USD": 1.0, "CAD": 0.72})
    cache_minutes: int = 60


class ListingConfig(BaseModel):
    exchange_priority: list[str] = Field(
        default_factory=lambda: ["TSX", "TSXV", "NASDAQ", "NYSE", "NYSE_AMERICAN", "CSE", "CBOE_CA", "OTC"]
    )


class OutcomesConfig(BaseModel):
    horizons: list[str] = Field(default_factory=lambda: ["15m", "60m", "eod", "1d", "5d"])
    track_interval_minutes: int = 15


class PaperConfig(BaseModel):
    risk_budget_usd: float = 100.0


class DemoConfig(BaseModel):
    """Trades démo (argent fictif). Inactif sans clés ALPACA_PAPER_KEY / ALPACA_PAPER_SECRET."""

    enabled: bool = True
    database_path: str = "data/trades_demo.db"
    interval_seconds: int = 60  # suivi des trades ouverts ; une nouvelle alerte est vue en 1 s
    risk_usd: float = 100.0
    max_position_usd: float = 5000.0
    max_open: int = 10
    max_decisions_per_day: int = 10
    stop_atr: float = 1.5
    reward_ratio: float = 2.0
    max_slippage_pct: float = 1.0
    max_decision_seconds: float = 180.0  # nouvelle lue en séance : au-delà de ce délai, pas de trade
    after_open_minutes: int = 5
    entry_window_minutes: int = 30
    fill_timeout_minutes: int = 10
    before_close_minutes: int = 10
    max_quote_age_minutes: int = 15


class Settings(BaseModel):
    database_path: str = "data/catalyst.db"
    extractor: ExtractorConfig = Field(default_factory=ExtractorConfig)
    notifier: NotifierConfig = Field(default_factory=NotifierConfig)
    quality: QualityConfig = Field(default_factory=QualityConfig)
    market: MarketConfig = Field(default_factory=MarketConfig)
    fx: FxConfig = Field(default_factory=FxConfig)
    listing: ListingConfig = Field(default_factory=ListingConfig)
    outcomes: OutcomesConfig = Field(default_factory=OutcomesConfig)
    paper: PaperConfig = Field(default_factory=PaperConfig)
    analyst: AnalystConfig = Field(default_factory=AnalystConfig)
    scanner: ScannerConfig = Field(default_factory=ScannerConfig)
    system: SystemConfig = Field(default_factory=SystemConfig)
    events: EventsConfig = Field(default_factory=EventsConfig)
    demo: DemoConfig = Field(default_factory=DemoConfig)


class MaterialityConfig(BaseModel):
    revenue_ratio_ramp: tuple[float, float] = (0.05, 0.50)
    mcap_ratio_ramp: tuple[float, float] = (0.05, 0.50)
    earnings_impact_ramp: tuple[float, float] = (0.005, 0.05)
    weights: dict[str, float] = Field(default_factory=lambda: {"revenue": 0.5, "earnings": 0.3, "mcap": 0.2})
    firmness_factor: dict[Firmness, float] = Field(
        default_factory=lambda: {
            Firmness.DEFINITIVE: 1.0,
            Firmness.FRAMEWORK_OR_UP_TO: 0.5,
            Firmness.UNKNOWN: 0.6,
            Firmness.LOI_MOU: 0.4,
            Firmness.PREFERRED_BIDDER: 0.4,
            Firmness.RUMOR: 0.2,
        }
    )
    duration_unknown_penalty: float = 0.8
    dilution_penalty: float = 0.4
    premium_ramp: tuple[float, float] = (0.05, 0.40)
    event_priors: dict[EventType, float] = Field(
        default_factory=lambda: {
            EventType.REGULATORY_APPROVAL: 0.55,
            EventType.REGULATORY_MILESTONE: 0.25,
            EventType.STRATEGIC_REVIEW: 0.35,
            EventType.MERGER: 0.35,
            EventType.ACQUISITION: 0.20,
            EventType.ACTIVISM: 0.15,
            EventType.EARNINGS: 0.15,
            EventType.OTHER: 0.10,
            EventType.SHAREHOLDER_VOTE: 0.05,
            EventType.CORPORATE_ACTION: 0.0,
            EventType.FINANCING: 0.0,
            EventType.CONTRACT_WIN: 0.25,
            EventType.TAKEOVER_TARGET: 0.40,
            EventType.PERMIT: 0.20,
            EventType.CLINICAL_RESULT: 0.15,
        }
    )
    # Événements sans modèle chiffré : coefficient selon la capitalisation (USD). [plafond, coefficient], triés.
    # Une même nouvelle fait bouger une micro-cap de 30 % et une méga-cap de 0,5 %.
    mcap_scale: list[tuple[float, float]] = Field(
        default_factory=lambda: [(3e8, 1.0), (2e9, 0.85), (1e10, 0.6), (1e30, 0.2)]
    )
    large_cap_usd: float = 1e10
    # Société sans revenus significatifs (revenus TTM < x % de la capitalisation, ou inconnus) :
    # une approbation de son 1er produit change sa valeur, d'où un bonus.
    pre_revenue_max_ratio: float = 0.05
    pre_revenue_boost: dict[EventType, float] = Field(default_factory=lambda: {EventType.REGULATORY_APPROVAL: 1.35})

    def firmness_of(self, firmness: Firmness) -> float:
        return self.firmness_factor.get(firmness, self.firmness_factor.get(Firmness.UNKNOWN, 0.6))

    def mcap_factor(self, mcap_usd: float | None) -> float:
        if mcap_usd is None:
            return 1.0
        for ceiling, factor in sorted(self.mcap_scale):
            if mcap_usd <= ceiling:
                return factor
        return self.mcap_scale[-1][1] if self.mcap_scale else 1.0


class PricedInConfig(BaseModel):
    fresh_max_atr: float = 0.5
    priced_in_min_atr: float = 2.0
    # Catalyseurs binaires (approbation) : la réaction normale dépasse largement 2 ATR.
    priced_in_min_atr_by_event: dict[EventType, float] = Field(default_factory=lambda: {EventType.REGULATORY_APPROVAL: 5.0})
    priced_in_fraction: float = 0.8
    min_merger_spread: float = 0.03
    market_disagrees_atr: float = -1.0

    def priced_in_atr_for(self, event_type: EventType | None) -> float:
        if event_type is None:
            return self.priced_in_min_atr
        return self.priced_in_min_atr_by_event.get(event_type, self.priced_in_min_atr)


class RvolConfig(BaseModel):
    high: float = 3.0
    min_minutes_since_open: float = 5
    min_history_sessions: int = 3
    # Pré/post-marché : RVOL compté seulement si au moins ce montant ($) a été échangé (sinon trop de bruit)
    ext_min_dollar_volume: float = 250_000


class LiquidityConfig(BaseModel):
    min_adv_usd: dict[str, float] = Field(
        default_factory=lambda: {
            "TSX": 250_000,
            "TSXV": 50_000,
            "CSE": 50_000,
            "CBOE_CA": 100_000,
            "NASDAQ": 500_000,
            "NYSE": 500_000,
            "NYSE_AMERICAN": 250_000,
            "OTC": 100_000,
        }
    )
    max_position_pct_adv: float = 0.01
    penny_price: float = 0.10


class RiskConfig(BaseModel):
    atr_period: int = 14
    stop_atr_multiple: float = 1.5


class TiersConfig(BaseModel):
    a_min_materiality: float = 0.60
    b_min_materiality: float = 0.35
    # Types qui peuvent atteindre le niveau A SANS modèle chiffré, si l'activité est confirmée (halt ou RVOL).
    # Une approbation FDA n'a pas de « montant » à valider, mais c'est le catalyseur binaire par excellence.
    a_without_monetary_model: list[EventType] = Field(default_factory=lambda: [EventType.REGULATORY_APPROVAL])
    # Niveau A = « on est SÛR qu'il va se passer quelque chose » : une nouvelle grosse mais incertaine (approbation FDA
    # pendant un halt : PYPD -18 % le 24/11) reste en B, avec son profil PROBABLE ou PARI.
    a_requires_sure_profile: bool = True


class ArbitrageConfig(BaseModel):
    """Arbitrage de fusion : acheter la cible d'un rachat signé EN ESPÈCES sous le prix offert (gain plafonné, probable)."""

    enabled: bool = True
    min_spread: float = 0.015  # sous 1,5 % d'écart restant : rien à gagner, on ne parle pas d'arbitrage
    # Niveau A : le gain doit valoir le risque d'échec. Avec une date de clôture annoncée, rendement ramené à un an ≥ 8 %
    # (un placement sans risque rapporte ~4 %) ; sans date, écart ≥ 3 %. En dessous : niveau B (« écart modeste »).
    min_annualized: float = 0.08
    min_spread_no_date: float = 0.03
    max_spread: float = 0.15  # au-delà, le marché doute du deal (concurrence, antitrust, financement) : pas « sûr »
    # Taux de réussite des rachats amicaux signés : ~90 % (2 182 deals 1990-2007, 8 % d'échecs). Estimation a priori.
    certitude_cash_definitive: float = 0.88
    certitude_other_definitive: float = 0.65  # contrepartie en actions ou mixte : il faudrait couvrir l'acheteur
    certitude_not_definitive: float = 0.4  # proposition, lettre d'intention, offre non sollicitée
    wide_spread_penalty: float = 0.2


class ProfileConfig(BaseModel):
    """Deux axes affichés sur chaque alerte : certitude (probabilité que le scénario se réalise) et potentiel (gain)."""

    sure_min: float = 0.7  # certitude ≥ 0,70 : profil SÛR
    probable_min: float = 0.5  # 0,50 à 0,70 : PROBABLE ; en dessous : PARI (si le potentiel est fort) ou FAIBLE
    big_materiality: float = 0.6  # matérialité ≥ 0,60 (ou prime ≥ 25 %) : potentiel fort
    big_potential_pct: float = 0.25
    # Certitude a priori par type d'événement (sans confirmation du marché). Hypothèses à recalibrer avec `catalyst report`.
    base_certitude: dict[EventType, float] = Field(
        default_factory=lambda: {
            EventType.TAKEOVER_TARGET: 0.75,  # rachat signé : le titre va vers le prix offert (s'il n'y est pas déjà)
            EventType.REGULATORY_APPROVAL: 0.45,  # souvent anticipée : COGT +17 %, mais PYPD -18 % le lendemain (24/11)
            EventType.CONTRACT_WIN: 0.5,
            EventType.MERGER: 0.45,
            EventType.EARNINGS: 0.4,
            EventType.CLINICAL_RESULT: 0.35,  # binaire : 3 hausses sur 7 « bons » résultats en novembre 2026
            EventType.STRATEGIC_REVIEW: 0.35,
            EventType.REGULATORY_MILESTONE: 0.35,
            EventType.ACQUISITION: 0.35,
            EventType.ACTIVISM: 0.35,
            EventType.PERMIT: 0.3,
            EventType.SHAREHOLDER_VOTE: 0.3,
            EventType.OTHER: 0.3,
            EventType.CORPORATE_ACTION: 0.2,
            EventType.FINANCING: 0.15,  # dilution : le sens attendu est la BAISSE
        }
    )
    activity_bonus: float = 0.15  # halt « nouvelle en attente » ou volume ≥ 3× : le marché confirme
    big_firm_bonus: float = 0.10  # montant ferme qui pèse lourd pour la société (matérialité ≥ big_materiality)
    not_definitive_penalty: float = 0.15
    market_disagrees_penalty: float = 0.2


class Thresholds(BaseModel):
    materiality: MaterialityConfig = Field(default_factory=MaterialityConfig)
    priced_in: PricedInConfig = Field(default_factory=PricedInConfig)
    rvol: RvolConfig = Field(default_factory=RvolConfig)
    liquidity: LiquidityConfig = Field(default_factory=LiquidityConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    tiers: TiersConfig = Field(default_factory=TiersConfig)
    arbitrage: ArbitrageConfig = Field(default_factory=ArbitrageConfig)
    profile: ProfileConfig = Field(default_factory=ProfileConfig)


class SectorMargins(BaseModel):
    default: float = 0.10
    sectors: dict[str, float] = Field(default_factory=dict)

    def margin_for(self, sector: str | None) -> float:
        if sector and sector in self.sectors:
            return self.sectors[sector]
        return self.default


class AppConfig(BaseModel):
    config_dir: str = "config"
    settings: Settings = Field(default_factory=Settings)
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    keywords: KeywordConfig = Field(default_factory=KeywordConfig)
    thresholds: Thresholds = Field(default_factory=Thresholds)
    margins: SectorMargins = Field(default_factory=SectorMargins)
    events: EventsFile = Field(default_factory=EventsFile)

    # --- secrets (environnement uniquement) ---
    @property
    def discord_webhook_url(self) -> str | None:
        return os.environ.get("DISCORD_WEBHOOK_URL") or None

    @property
    def alpaca_paper_keys(self) -> tuple[str, str] | None:
        key, secret = os.environ.get("ALPACA_PAPER_KEY"), os.environ.get("ALPACA_PAPER_SECRET")
        return (key, secret) if key and secret else None

    @property
    def ollama_base_url(self) -> str:
        return os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    return data or {}


def load_dotenv(path: Path) -> None:
    """Mini-lecteur de .env (sans dépendance). N'écrase pas une variable déjà définie."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


def load_config(config_dir: str | Path = "config") -> AppConfig:
    base = Path(config_dir)
    load_dotenv(base.parent / ".env")
    return AppConfig(
        config_dir=str(base),
        settings=Settings.model_validate(_load_yaml(base / "settings.yaml")),
        sources=SourcesConfig.model_validate(_load_yaml(base / "sources.yaml")),
        keywords=KeywordConfig.model_validate(_load_yaml(base / "keywords.yaml")),
        thresholds=Thresholds.model_validate(_load_yaml(base / "thresholds.yaml")),
        margins=SectorMargins.model_validate(_load_yaml(base / "sector_margins.yaml")),
        events=EventsFile.model_validate(_load_yaml(base / "events.yaml")),
    )
