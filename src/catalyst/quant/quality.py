"""Tri de qualité : qu'est-ce qui mérite une alerte tout de suite, et dans quel ordre présenter le reste le soir ?

Fonctions PURES. Le niveau A/B/C ne change pas (il reste rejouable) : on décide seulement quand et comment le montrer.
- alerte immédiate : titre réellement échangeable ET (niveau A, ou niveau B que le marché confirme) ;
- tout le reste attend la liste « À analyser » du soir, classée par priorité, au plus quelques titres.
"""

from __future__ import annotations

from catalyst.config import QualityConfig
from catalyst.models import Flag, MarketFeatures, PricedIn, ScoreResult, Tier

_SOLID_PROFILES = {"SUR", "PROBABLE"}


def is_big_enough(market_cap_usd: float | None, dollar_volume_usd: float | None, cfg: QualityConfig) -> bool:
    """Valeur inconnue = non : sans ces deux chiffres, impossible de dire si on peut entrer et sortir du titre."""
    return (market_cap_usd or 0) >= cfg.min_market_cap_usd and (dollar_volume_usd or 0) >= cfg.min_dollar_volume_usd


def hold_reason(feat: MarketFeatures, score: ScoreResult, cfg: QualityConfig) -> str | None:
    """None = alerter maintenant ; sinon, pourquoi on attend."""
    if not is_big_enough(feat.market_cap_usd, feat.adv20_usd, cfg):
        return "société trop petite ou titre trop peu échangé"
    if score.tier == Tier.A:
        return None
    if Flag.MARKET_DISAGREES in score.flags:
        return "le titre baisse malgré la nouvelle"
    if not score.activity_confirmed:
        return "le marché n'a pas encore confirmé"
    if score.profile not in _SOLID_PROFILES:
        return "issue trop incertaine"
    return None


def news_priority(feat: MarketFeatures, score: ScoreResult) -> float:
    """0 à 100 : taille de la nouvelle (40), marché qui confirme (25), certitude (20), facilité d'échange (10)."""
    disagrees = Flag.MARKET_DISAGREES in score.flags
    points = 40 * score.materiality + 20 * (score.certitude or 0) + _liquidity_points(feat.adv20_usd)
    points += 25 if score.activity_confirmed and not disagrees else 0
    points -= 25 if disagrees else 0
    points -= 10 if Flag.DILUTION in score.flags else 0
    points -= 15 if score.priced_in == PricedIn.PRICED_IN else 0
    return round(max(0.0, min(points, 100.0)), 1)


def mover_priority(change_pct: float, dollar_volume_usd: float, news: float | None, known_cause: bool) -> float:
    """Forte hausse du jour. `news` = priorité de la nouvelle si le bot l'a notée. Le marché a déjà confirmé (25)."""
    points = 25 + min(change_pct / 30, 1) * 20 + _liquidity_points(dollar_volume_usd) + (15 if known_cause else 5)
    points -= 15 if change_pct > 80 else 0  # l'essentiel du mouvement est probablement fait
    return round(max(0.0, min(max(points, news or 0), 100.0)), 1)


def _liquidity_points(dollar_volume_usd: float | None) -> float:
    return min((dollar_volume_usd or 0) / 5e6, 1) * 10
