"""« Priced-in » : quelle part de la réaction a déjà eu lieu DEPUIS LA PUBLICATION ?

Mesuré en ATR (le titre a-t-il bougé de façon anormale pour SA volatilité ?) plutôt
qu'avec un seuil fixe de +10 % depuis l'ouverture.
"""

from __future__ import annotations

from catalyst.config import PricedInConfig
from catalyst.models import EventType, HaltStatus, MarketFeatures, PricedIn


def classify_priced_in(
    feat: MarketFeatures,
    cfg: PricedInConfig,
    expected_move_pct: float | None = None,
    spread_remaining: float | None = None,
    event_type: EventType | None = None,
) -> PricedIn:
    if feat.halt.status == HaltStatus.HALTED:
        return PricedIn.FRESH  # cours figé au dernier prix avant l'arrêt
    if spread_remaining is not None and spread_remaining <= cfg.min_merger_spread:
        return PricedIn.PRICED_IN  # le titre cote déjà presque au prix d'offre
    if feat.move_pct is not None and expected_move_pct and expected_move_pct > 0:
        if feat.move_pct / expected_move_pct >= cfg.priced_in_fraction:
            return PricedIn.PRICED_IN
    if feat.move_atr is None:
        return PricedIn.UNKNOWN
    if feat.move_atr >= cfg.priced_in_atr_for(event_type):
        return PricedIn.PRICED_IN
    if feat.move_atr < cfg.fresh_max_atr:
        return PricedIn.FRESH
    return PricedIn.PARTIAL
