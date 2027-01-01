"""Un événement à venir est-il MAJEUR ? Tout le marché est lu ; seules ces nouvelles-là méritent une alerte.

Trois conditions, toutes vérifiables : une société assez grosse, un titre assez échangé, et un enjeu assez lourd
(décision réglementaire sur un produit, ou montant important par rapport à la valeur de la société).
Les votes d'actionnaires, résultats, clôtures et conférences sont enregistrés mais n'alertent pas : ils sont trop
nombreux, et leur issue est le plus souvent déjà attendue.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from catalyst.events.extract import EventKind
from catalyst.models import MarketData
from catalyst.textutil import fold

if TYPE_CHECKING:
    from catalyst.config import EventsConfig

_DECISION_RE = re.compile(r"pdufa|target action date|goal date|advisory committee|adcomm?\b|decision|ruling|rule on")
_MONEY_KINDS = frozenset({EventKind.CONTRACT, EventKind.DEADLINE, EventKind.HEARING})


def is_major(kind: str, quote: str, amount_usd: float | None, md: MarketData, rate: float | None, cfg: EventsConfig) -> bool | None:
    """None = données de marché manquantes, impossible à juger pour l'instant."""
    event = EventKind(kind)
    if event is EventKind.REGULATORY:
        if not _DECISION_RE.search(fold(quote)):
            return False
    elif event not in _MONEY_KINDS or not amount_usd:
        return False
    bars = md.daily_bars()[-20:]
    if not md.market_cap or not rate or not bars:
        return None
    cap = md.market_cap * rate
    if cap < cfg.min_market_cap_usd or sum(b.v * b.c for b in bars) / len(bars) * rate < cfg.min_dollar_volume_usd:
        return False
    if event is EventKind.REGULATORY:
        return cap <= cfg.regulatory_max_cap_usd
    return amount_usd >= cfg.min_amount_usd or amount_usd / cap >= cfg.min_amount_to_cap
