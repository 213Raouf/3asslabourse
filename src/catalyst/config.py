"""Chargement de la configuration (config/*.yaml) dans des modèles validés.

Les secrets (webhook Discord, clés API) ne sont JAMAIS dans les YAML : variables d'environnement.
"""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from catalyst.models import EventType, Firmness, SourceTier


class FeedConfig(BaseModel):
    name: str
    url: str = ""
    enabled: bool = True
    tier: SourceTier = SourceTier.OFFICIAL_WIRE
    fetch_full_text: bool = True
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


class KeywordConfig(BaseModel):
    triggers: list[str] = Field(default_factory=list)
    dilution: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)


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
        default_factory=lambda: {"triage": "gemini-3.5-flash-lite", "research": "gemini-3.6-flash", "analyst": "gemini-3.6-flash"}
    )
    thinking: dict[str, str] = Field(default_factory=lambda: {"triage": "low", "research": "low", "analyst": "medium"})
    timeout_seconds: float = 120.0


class AnthropicAnalystConfig(BaseModel):
    """Claude (secours ou principal). Clé : ANTHROPIC_API_KEY."""

    enabled: bool = True
    requests_per_minute: float = 0.0
    max_concurrency: int = 2
    web_search: bool = True
    web_search_max_uses: int = 6
    models: dict[str, str] = Field(
        default_factory=lambda: {"triage": "claude-haiku-5-5", "research": "claude-opus-5-5", "analyst": "claude-opus-5-5"}
    )
    effort: dict[str, str] = Field(default_factory=lambda: {"triage": "low", "research": "medium", "analyst": "high"})
    timeout_seconds: float = 240.0


class AnalystConfig(BaseModel):
    """Workflow d'analyse IA en 3 agents (filtre -> recherche -> analyste). Ne change JAMAIS le niveau A/B/C."""

    enabled: bool = True
    # Ordre de préférence : le premier fournisseur utilisable est le principal, les suivants servent de secours
    # (quota du jour épuisé, service indisponible après les nouvelles tentatives).
    providers: list[str] = Field(default_factory=lambda: ["gemini", "anthropic"])
    min_tier: str = "B"
    triage: bool = True  # agent 1 : écarte le bruit avant de dépenser les appels coûteux (les alertes A passent toujours)
    research: bool = True  # agent 2 : recherche web (seulement si un fournisseur la propose)
    max_pending: int = 6  # analyses en file d'attente au maximum (au-delà, on saute : l'alerte est déjà envoyée)
    max_tokens: int = 16000
    dossier_timeout_seconds: float = 25.0
    retry: RetryConfig = Field(default_factory=RetryConfig)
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


class Settings(BaseModel):
    database_path: str = "data/catalyst.db"
    extractor: ExtractorConfig = Field(default_factory=ExtractorConfig)
    notifier: NotifierConfig = Field(default_factory=NotifierConfig)
    market: MarketConfig = Field(default_factory=MarketConfig)
    fx: FxConfig = Field(default_factory=FxConfig)
    listing: ListingConfig = Field(default_factory=ListingConfig)
    outcomes: OutcomesConfig = Field(default_factory=OutcomesConfig)
    paper: PaperConfig = Field(default_factory=PaperConfig)
    analyst: AnalystConfig = Field(default_factory=AnalystConfig)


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


class Thresholds(BaseModel):
    materiality: MaterialityConfig = Field(default_factory=MaterialityConfig)
    priced_in: PricedInConfig = Field(default_factory=PricedInConfig)
    rvol: RvolConfig = Field(default_factory=RvolConfig)
    liquidity: LiquidityConfig = Field(default_factory=LiquidityConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    tiers: TiersConfig = Field(default_factory=TiersConfig)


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

    # --- secrets (environnement uniquement) ---
    @property
    def discord_webhook_url(self) -> str | None:
        return os.environ.get("DISCORD_WEBHOOK_URL") or None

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
    )
