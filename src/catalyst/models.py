"""Modèles de données partagés entre les étapes du pipeline.

Règle d'isolation : chaque étape ne reçoit que le modèle dont elle a besoin.
- Extraction : NewsItem -> Extraction / Catalyst (jamais de prix)
- Quant      : Catalyst + MarketFeatures -> ScoreResult (jamais le texte brut)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class SourceTier(StrEnum):
    OFFICIAL_WIRE = "OFFICIAL_WIRE"
    REGULATORY_FILING = "REGULATORY_FILING"
    MEDIA = "MEDIA"
    MANUAL = "MANUAL"


class EventType(StrEnum):
    CONTRACT_WIN = "CONTRACT_WIN"
    TAKEOVER_TARGET = "TAKEOVER_TARGET"  # la société émettrice est la cible
    ACQUISITION = "ACQUISITION"  # la société émettrice achète
    MERGER = "MERGER"
    STRATEGIC_REVIEW = "STRATEGIC_REVIEW"  # annoncé par la société elle-même (conseil d'administration)
    REGULATORY_APPROVAL = "REGULATORY_APPROVAL"  # un régulateur APPROUVE un produit (FDA, EMA, Santé Canada...)
    REGULATORY_MILESTONE = "REGULATORY_MILESTONE"  # étape : désignation, dépôt accepté, accord sur un protocole...
    # Permis / autorisation administrative (forage, levé, bail minier, évaluation environnementale, accord ministériel) :
    # séparé des approbations de produits, qu'il gonflait (un permis de levé par drone notait plus qu'une approbation FDA).
    PERMIT = "PERMIT"
    CLINICAL_RESULT = "CLINICAL_RESULT"  # résultats d'essai clinique (topline, critère principal atteint ou non)
    SHAREHOLDER_VOTE = "SHAREHOLDER_VOTE"  # vote des actionnaires (souvent sur un deal déjà connu)
    CORPORATE_ACTION = "CORPORATE_ACTION"  # regroupement d'actions, changement de nom, conférences...
    ACTIVISM = "ACTIVISM"  # un TIERS (actionnaire activiste) réclame quelque chose : opinion, pas décision
    FINANCING = "FINANCING"  # émission d'actions => dilutif
    EARNINGS = "EARNINGS"
    OTHER = "OTHER"


class Firmness(StrEnum):
    DEFINITIVE = "DEFINITIVE"
    FRAMEWORK_OR_UP_TO = "FRAMEWORK_OR_UP_TO"
    LOI_MOU = "LOI_MOU"
    PREFERRED_BIDDER = "PREFERRED_BIDDER"
    RUMOR = "RUMOR"
    UNKNOWN = "UNKNOWN"


class HaltStatus(StrEnum):
    HALTED = "HALTED"
    NOT_HALTED = "NOT_HALTED"
    UNKNOWN = "UNKNOWN"


class PricedIn(StrEnum):
    FRESH = "FRESH"
    PARTIAL = "PARTIAL"
    PRICED_IN = "PRICED_IN"
    UNKNOWN = "UNKNOWN"


class Tier(StrEnum):
    A = "A"
    B = "B"
    C = "C"


class NewsStatus(StrEnum):
    NEW = "NEW"
    DUPLICATE = "DUPLICATE"
    FILTERED = "FILTERED"
    HALT_NOTICE = "HALT_NOTICE"
    REJECTED = "REJECTED"
    SCORED = "SCORED"
    ERROR = "ERROR"


class Flag(StrEnum):
    """Drapeaux de qualité. Ceux de SEVERE_FLAGS empêchent une alerte de niveau A."""

    # extraction
    TICKER_FROM_LLM = "TICKER_FROM_LLM"
    TICKER_DISAGREE = "TICKER_DISAGREE"
    TICKER_UNCERTAIN = "TICKER_UNCERTAIN"
    NAME_UNCHECKED = "NAME_UNCHECKED"
    AMOUNT_UNGROUNDED = "AMOUNT_UNGROUNDED"
    AMOUNT_FROM_RULES = "AMOUNT_FROM_RULES"
    CURRENCY_ASSUMED = "CURRENCY_ASSUMED"
    DURATION_UNKNOWN = "DURATION_UNKNOWN"
    DURATION_FROM_LLM = "DURATION_FROM_LLM"
    MULTI_YEAR_UNSPECIFIED = "MULTI_YEAR_UNSPECIFIED"
    FIRMNESS_DISAGREE = "FIRMNESS_DISAGREE"
    EVENT_TYPE_DISAGREE = "EVENT_TYPE_DISAGREE"
    OFFER_PRICE_UNGROUNDED = "OFFER_PRICE_UNGROUNDED"
    DILUTION = "DILUTION"
    LLM_FAILED = "LLM_FAILED"
    BODY_TRUNCATED = "BODY_TRUNCATED"
    BODY_MISSING = "BODY_MISSING"
    PUBLISHED_TIME_MISSING = "PUBLISHED_TIME_MISSING"
    OTC_LISTING = "OTC_LISTING"
    # marché
    PRICE_MISSING = "PRICE_MISSING"
    PRICE_DELAYED = "PRICE_DELAYED"
    STALE_QUOTE = "STALE_QUOTE"
    MCAP_MISSING = "MCAP_MISSING"
    REVENUE_MISSING = "REVENUE_MISSING"
    ATR_MISSING = "ATR_MISSING"
    ADV_MISSING = "ADV_MISSING"
    INTRADAY_MISSING = "INTRADAY_MISSING"
    REF_FROM_PREV_CLOSE = "REF_FROM_PREV_CLOSE"
    RVOL_DEFAULT_CURVE = "RVOL_DEFAULT_CURVE"
    HALT_UNKNOWN = "HALT_UNKNOWN"
    FX_STATIC = "FX_STATIC"
    FX_MISSING = "FX_MISSING"
    OUTSIDE_SESSION = "OUTSIDE_SESSION"
    EXTENDED_HOURS = "EXTENDED_HOURS"
    PENNY_STOCK = "PENNY_STOCK"
    LARGE_CAP = "LARGE_CAP"
    PRE_REVENUE = "PRE_REVENUE"
    # score
    NO_MONETARY_MODEL = "NO_MONETARY_MODEL"
    ESTIMATED_PREMIUM = "ESTIMATED_PREMIUM"
    ACQUIRER_SIDE = "ACQUIRER_SIDE"
    MARKET_DISAGREES = "MARKET_DISAGREES"
    LIQUIDITY_LOW = "LIQUIDITY_LOW"


SEVERE_FLAGS: frozenset[str] = frozenset(
    {
        Flag.TICKER_UNCERTAIN,
        Flag.AMOUNT_UNGROUNDED,
        Flag.PRICE_MISSING,
        Flag.MCAP_MISSING,
    }
)

FLAG_LABELS_FR: dict[str, str] = {
    Flag.TICKER_FROM_LLM: "ticker trouvé par le LLM seulement",
    Flag.TICKER_DISAGREE: "ticker LLM ≠ ticker du communiqué",
    Flag.TICKER_UNCERTAIN: "nom de société ≠ fiche boursière",
    Flag.NAME_UNCHECKED: "nom de société non vérifié",
    Flag.AMOUNT_UNGROUNDED: "montant introuvable dans le texte",
    Flag.AMOUNT_FROM_RULES: "montant LLM rejeté, montant regex utilisé",
    Flag.CURRENCY_ASSUMED: "devise supposée",
    Flag.DURATION_UNKNOWN: "durée du contrat inconnue",
    Flag.DURATION_FROM_LLM: "durée fournie par le LLM",
    Flag.MULTI_YEAR_UNSPECIFIED: "pluriannuel sans durée précise",
    Flag.FIRMNESS_DISAGREE: "fermeté incertaine (règles ≠ LLM)",
    Flag.EVENT_TYPE_DISAGREE: "type d'événement incertain",
    Flag.OFFER_PRICE_UNGROUNDED: "prix d'offre introuvable dans le texte",
    Flag.DILUTION: "financement / dilution mentionné",
    Flag.LLM_FAILED: "LLM indisponible (règles seules)",
    Flag.BODY_TRUNCATED: "texte tronqué",
    Flag.BODY_MISSING: "texte complet indisponible (résumé RSS seul)",
    Flag.PUBLISHED_TIME_MISSING: "heure de publication inconnue",
    Flag.OTC_LISTING: "cotation OTC",
    Flag.PRICE_MISSING: "prix indisponible",
    Flag.PRICE_DELAYED: "prix retardé",
    Flag.STALE_QUOTE: "dernière transaction ancienne",
    Flag.MCAP_MISSING: "capitalisation inconnue",
    Flag.REVENUE_MISSING: "revenus TTM inconnus",
    Flag.ATR_MISSING: "ATR incalculable",
    Flag.ADV_MISSING: "volume moyen inconnu",
    Flag.INTRADAY_MISSING: "pas de données intrajournalières",
    Flag.REF_FROM_PREV_CLOSE: "cours de référence = clôture précédente",
    Flag.RVOL_DEFAULT_CURVE: "RVOL estimé (courbe par défaut)",
    Flag.HALT_UNKNOWN: "statut de halt inconnu",
    Flag.FX_STATIC: "taux de change statique",
    Flag.FX_MISSING: "taux de change manquant",
    Flag.OUTSIDE_SESSION: "hors séance",
    Flag.EXTENDED_HOURS: "prix et volume pré/post-marché (peu de volume, écarts larges)",
    Flag.PENNY_STOCK: "penny stock",
    Flag.LARGE_CAP: "grosse capitalisation : il faut une très grosse nouvelle pour bouger le cours",
    Flag.PRE_REVENUE: "société sans revenus significatifs : un 1er produit approuvé change sa valeur",
    Flag.NO_MONETARY_MODEL: "pas de modèle chiffré pour ce type d'événement",
    Flag.ESTIMATED_PREMIUM: "prime estimée (valeur d'entreprise ≠ valeur des actions)",
    Flag.ACQUIRER_SIDE: "société acheteuse (impact incertain)",
    Flag.MARKET_DISAGREES: "le titre baisse malgré la nouvelle",
    Flag.LIQUIDITY_LOW: "liquidité insuffisante",
}


# ---------------------------------------------------------------------------
# Étape 1 — ingestion
# ---------------------------------------------------------------------------


class NewsItem(BaseModel):
    source: str
    source_tier: SourceTier = SourceTier.OFFICIAL_WIRE
    external_id: str | None = None
    url: str | None = None
    title: str
    summary: str = ""
    body: str = ""
    t_published: datetime | None = None
    t_seen: datetime
    db_id: int | None = None

    @property
    def text(self) -> str:
        """Texte complet utilisé par l'extraction (titre + corps, sinon résumé)."""
        main = self.body if self.body else self.summary
        return f"{self.title}\n\n{main}".strip()


# ---------------------------------------------------------------------------
# Étape 2 — extraction
# ---------------------------------------------------------------------------


class Listing(BaseModel):
    exchange: str  # TSX, TSXV, CSE, CBOE_CA, NASDAQ, NYSE, NYSE_AMERICAN, OTC
    symbol: str  # tel qu'écrit dans le communiqué (ex. "DRX", "QBR.B")
    yahoo_symbol: str  # ex. "DRX.TO", "QBR-B.TO"

    @property
    def is_canadian(self) -> bool:
        return self.exchange in {"TSX", "TSXV", "CSE", "CBOE_CA"}

    @property
    def cashtag(self) -> str:
        return "$" + self.symbol.split(".")[0]


class Extraction(BaseModel):
    """Sortie brute d'un extracteur (règles ou LLM). Rien n'y est encore vérifié."""

    ticker: str | None = None
    exchange: str | None = None
    company: str | None = None
    event_type: EventType = EventType.OTHER
    monetary_value: float | None = Field(default=None, description="en unités de la devise")
    currency: str | None = None
    duration_months: float | None = None
    firmness: Firmness = Firmness.UNKNOWN
    offer_price_per_share: float | None = None
    offer_currency: str | None = None
    dilution_flag: bool = False
    counterparty: str | None = None
    evidence: str | None = None
    confidence: float = 0.5


class Catalyst(BaseModel):
    """Catalyseur vérifié (fusion règles + LLM + contrôles)."""

    news_id: int | None = None
    listing: Listing | None = None
    other_listings: list[Listing] = Field(default_factory=list)
    company: str | None = None
    event_type: EventType = EventType.OTHER
    monetary_value: float | None = None
    currency: str | None = None
    currency_assumed: bool = False
    value_usd: float | None = None
    duration_months: float | None = None
    firmness: Firmness = Firmness.UNKNOWN
    offer_price_per_share: float | None = None
    offer_currency: str | None = None
    offer_price_quote_ccy: float | None = None  # prix offert converti dans la devise de cotation
    offer_cash: bool | None = None  # contrepartie en espèces (True), en actions (False), mixte ou inconnue (None)
    expected_close_months: float | None = None  # mois restants jusqu'à la clôture annoncée du rachat
    expected_close_text: str | None = None  # ex. « first quarter of 2027 »
    dilution_flag: bool = False
    counterparty: str | None = None
    extractor: str = "rules"
    confidence: float = 0.5
    flags: list[str] = Field(default_factory=list)
    rejected: bool = False
    reject_reason: str | None = None

    def add_flag(self, flag: str) -> None:
        if flag not in self.flags:
            self.flags.append(flag)


# ---------------------------------------------------------------------------
# Étape 3 — marché
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Bar:
    """Barre OHLCV. `t` = début de la barre, en UTC (tz-aware)."""

    t: datetime
    o: float
    h: float
    l: float  # noqa: E741
    c: float
    v: float


class MarketData(BaseModel):
    """Données brutes d'un fournisseur (yfinance, statique...)."""

    symbol: str
    provider: str
    fetched_at: datetime
    quote_currency: str | None = None
    financial_currency: str | None = None
    last_price: float | None = None
    prev_close: float | None = None
    quote_time: datetime | None = None
    day_volume: float | None = None
    market_cap: float | None = None  # devise de cotation
    revenue_ttm: float | None = None  # devise financière
    shares_outstanding: float | None = None
    sector: str | None = None
    industry: str | None = None
    long_name: str | None = None
    short_name: str | None = None
    daily: list[tuple[datetime, float, float, float, float, float]] = Field(default_factory=list)
    intraday: list[tuple[datetime, float, float, float, float, float]] = Field(default_factory=list)
    delay_minutes: int = 0
    errors: list[str] = Field(default_factory=list)

    def daily_bars(self) -> list[Bar]:
        return [Bar(*row) for row in self.daily]

    def intraday_bars(self) -> list[Bar]:
        return [Bar(*row) for row in self.intraday]


class HaltInfo(BaseModel):
    status: HaltStatus = HaltStatus.UNKNOWN
    source: str | None = None
    since: datetime | None = None
    reason: str | None = None


class MarketFeatures(BaseModel):
    """Mesures dérivées (stockées en base => le scoring est rejouable hors-ligne)."""

    symbol: str
    provider: str
    computed_at: datetime
    quote_currency: str | None = None
    fx_to_usd: float | None = None
    last_price: float | None = None
    prev_close: float | None = None
    quote_time: datetime | None = None
    market_cap_usd: float | None = None
    revenue_ttm_usd: float | None = None
    sector: str | None = None
    long_name: str | None = None
    ref_price: float | None = None
    ref_time: datetime | None = None
    ref_method: str | None = None
    move_pct: float | None = None
    move_atr: float | None = None
    atr: float | None = None
    atr_pct: float | None = None
    adv20_shares: float | None = None
    adv20_usd: float | None = None
    high_52w: float | None = None
    pct_from_52w_high: float | None = None
    rvol: float | None = None
    rvol_method: str | None = None
    ext_price: float | None = None  # dernier prix pré/post-marché (hors séance seulement)
    ext_volume: float | None = None  # volume pré/post-marché du jour
    session_state: str | None = None
    minutes_since_open: float | None = None
    halt: HaltInfo = Field(default_factory=HaltInfo)
    delay_minutes: int = 0
    flags: list[str] = Field(default_factory=list)

    def add_flag(self, flag: str) -> None:
        if flag not in self.flags:
            self.flags.append(flag)


# ---------------------------------------------------------------------------
# Score et alerte
# ---------------------------------------------------------------------------


class RiskPlan(BaseModel):
    entry: float
    stop: float
    risk_per_share: float
    max_shares: int
    max_position_usd: float | None = None
    currency: str | None = None


class ScoreResult(BaseModel):
    materiality: float
    has_monetary_model: bool
    components: dict[str, float | None] = Field(default_factory=dict)
    firmness_factor: float = 1.0
    expected_move_pct: float | None = None
    priced_in: PricedIn = PricedIn.UNKNOWN
    activity_confirmed: bool = False
    liquidity_ok: bool | None = None
    max_position_usd: float | None = None
    risk: RiskPlan | None = None
    total: float = 0.0
    tier: Tier = Tier.C
    reasons: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    # Lecture en deux axes (voir quant/score.py) : est-on SÛR que le scénario se réalise, et combien peut-il rapporter ?
    playbook: str | None = None  # ARBITRAGE, HALT, RACHAT, APPROBATION, CONTRAT, ESSAI, AUTRE
    certitude: float | None = None  # estimation a priori 0-1 (taux de réussite documenté du type de cas), à calibrer
    certitude_reason: str | None = None
    potential_pct: float | None = None  # gain visé si le scénario se réalise (écart au prix offert, prime…), si chiffrable
    downside_pct: float | None = None  # perte si le scénario échoue (retour au cours d'avant l'annonce), si chiffrable
    annualized_pct: float | None = None  # arbitrage : rendement ramené à un an (date de clôture annoncée)
    profile: str | None = None  # SUR | PROBABLE | PARI | FAIBLE

    def add_flag(self, flag: str) -> None:
        if flag not in self.flags:
            self.flags.append(flag)
