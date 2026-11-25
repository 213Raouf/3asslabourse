"""Matérialité : la nouvelle est-elle GROSSE pour CETTE société ?

Remplace le ratio unique « contrat / capitalisation » par :
- valeur ANNUALISÉE du contrat (un contrat de 600 M$ sur 10 ans ≠ 600 M$ sur 1 an) ;
- ratio aux revenus TTM (ce que le contrat change réellement à l'activité) ;
- impact implicite sur les bénéfices (marge sectorielle, hypothèse explicite) ;
- fermeté (définitif ≠ lettre d'intention ≠ « jusqu'à ») et pénalité de dilution.
Pour une cible d'acquisition : la prime offerte vs le cours pré-annonce.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from catalyst.config import MaterialityConfig, SectorMargins
from catalyst.models import Catalyst, EventType, Firmness, Flag, MarketFeatures


def ramp_log(x: float | None, lo: float, hi: float) -> float:
    """0 sous `lo`, 1 au-dessus de `hi`, interpolation logarithmique entre les deux."""
    if x is None or x <= 0 or lo <= 0 or hi <= lo:
        return 0.0
    if x <= lo:
        return 0.0
    if x >= hi:
        return 1.0
    return (math.log(x) - math.log(lo)) / (math.log(hi) - math.log(lo))


def ramp_lin(x: float | None, lo: float, hi: float) -> float:
    if x is None or hi <= lo:
        return 0.0
    return min(1.0, max(0.0, (x - lo) / (hi - lo)))


@dataclass
class MaterialityResult:
    score: float
    has_monetary_model: bool
    components: dict[str, float | None] = field(default_factory=dict)
    firmness_factor: float = 1.0
    expected_move_pct: float | None = None
    flags: list[str] = field(default_factory=list)


def is_pre_revenue(feat: MarketFeatures, cfg: MaterialityConfig) -> bool:
    """Pas de revenus connus, ou revenus TTM < x % de la capitalisation (biotech avant son 1er produit...)."""
    if feat.market_cap_usd is None:
        return False
    if feat.revenue_ttm_usd is None:
        return True
    return feat.revenue_ttm_usd / feat.market_cap_usd < cfg.pre_revenue_max_ratio


def _prior(cat: Catalyst, cfg: MaterialityConfig, flags: list[str], feat: MarketFeatures | None = None) -> MaterialityResult:
    prior = cfg.event_priors.get(cat.event_type, 0.1)
    factor = cfg.firmness_of(Firmness.RUMOR) if cat.firmness == Firmness.RUMOR else 1.0
    if cat.dilution_flag and cat.event_type != EventType.FINANCING:
        factor *= cfg.dilution_penalty
    comps: dict[str, float | None] = {}
    if feat is not None:
        # Sans montant à rapporter à la taille de la société, c'est la capitalisation qui fait l'échelle.
        cap_factor = cfg.mcap_factor(feat.market_cap_usd)
        if cap_factor != 1.0:
            comps["mcap_factor"] = cap_factor
            factor *= cap_factor
        if feat.market_cap_usd is not None and feat.market_cap_usd >= cfg.large_cap_usd:
            flags.append(Flag.LARGE_CAP)
        boost = cfg.pre_revenue_boost.get(cat.event_type)
        if boost and is_pre_revenue(feat, cfg):
            comps["pre_revenue_boost"] = boost
            factor *= boost
            flags.append(Flag.PRE_REVENUE)
    flags.append(Flag.NO_MONETARY_MODEL)
    return MaterialityResult(
        score=min(prior * factor, 1.0), has_monetary_model=False, components=comps, firmness_factor=factor, flags=flags
    )


def _contract(cat: Catalyst, feat: MarketFeatures, cfg: MaterialityConfig, margins: SectorMargins) -> MaterialityResult:
    flags: list[str] = []
    if cat.value_usd is None or (feat.market_cap_usd is None and feat.revenue_ttm_usd is None):
        return _prior(cat, cfg, flags, feat)
    years = max((cat.duration_months or 12) / 12.0, 1.0)
    annual = cat.value_usd / years
    margin = margins.margin_for(feat.sector)
    comps: dict[str, float | None] = {
        "annual_value_usd": annual,
        "revenue_ratio": annual / feat.revenue_ttm_usd if feat.revenue_ttm_usd else None,
        "mcap_ratio": cat.value_usd / feat.market_cap_usd if feat.market_cap_usd else None,
        "earnings_impact": annual * margin / feat.market_cap_usd if feat.market_cap_usd else None,
        "margin_assumed": margin,
    }
    parts = {
        "revenue": ramp_log(comps["revenue_ratio"], *cfg.revenue_ratio_ramp) if comps["revenue_ratio"] is not None else None,
        "earnings": ramp_log(comps["earnings_impact"], *cfg.earnings_impact_ramp) if comps["earnings_impact"] is not None else None,
        "mcap": ramp_log(comps["mcap_ratio"], *cfg.mcap_ratio_ramp) if comps["mcap_ratio"] is not None else None,
    }
    available = {k: v for k, v in parts.items() if v is not None}
    weight = sum(cfg.weights.get(k, 0) for k in available)
    base = sum(v * cfg.weights.get(k, 0) for k, v in available.items()) / weight if weight else 0.0
    for k, v in parts.items():
        comps[f"s_{k}"] = v
    factor = cfg.firmness_of(cat.firmness)
    if cat.duration_months is None:
        factor *= cfg.duration_unknown_penalty
    if cat.dilution_flag:
        factor *= cfg.dilution_penalty
    return MaterialityResult(score=base * factor, has_monetary_model=True, components=comps, firmness_factor=factor, flags=flags)


def _takeover(cat: Catalyst, feat: MarketFeatures, cfg: MaterialityConfig) -> MaterialityResult:
    flags: list[str] = []
    premium = None
    if cat.offer_price_quote_ccy and feat.ref_price:
        premium = cat.offer_price_quote_ccy / feat.ref_price - 1
    elif cat.value_usd and feat.market_cap_usd:
        premium = cat.value_usd / feat.market_cap_usd - 1
        flags.append(Flag.ESTIMATED_PREMIUM)
    if premium is None:
        return _prior(cat, cfg, flags, feat)
    factor = cfg.firmness_of(cat.firmness)
    score = ramp_lin(premium, *cfg.premium_ramp) * factor
    comps: dict[str, float | None] = {"premium": premium}
    if cat.offer_price_quote_ccy and feat.last_price:
        comps["spread_remaining"] = cat.offer_price_quote_ccy / feat.last_price - 1
    return MaterialityResult(
        score=score,
        has_monetary_model=True,
        components=comps,
        firmness_factor=factor,
        expected_move_pct=max(premium, 0.0),
        flags=flags,
    )


def compute_materiality(
    cat: Catalyst, feat: MarketFeatures, cfg: MaterialityConfig, margins: SectorMargins
) -> MaterialityResult:
    if cat.event_type == EventType.CONTRACT_WIN:
        return _contract(cat, feat, cfg, margins)
    if cat.event_type == EventType.TAKEOVER_TARGET:
        return _takeover(cat, feat, cfg)
    if cat.event_type in (EventType.MERGER, EventType.SHAREHOLDER_VOTE) and cat.offer_price_quote_ccy:
        # Vote sur un rachat déjà connu : le cours de référence intègre déjà l'offre => prime ~0, écart restant affiché
        return _takeover(cat, feat, cfg)
    result = _prior(cat, cfg, [], feat)
    if cat.event_type == EventType.ACQUISITION:
        result.flags.append(Flag.ACQUIRER_SIDE)
        if cat.value_usd and feat.market_cap_usd:
            result.components["deal_to_mcap"] = cat.value_usd / feat.market_cap_usd
    return result
