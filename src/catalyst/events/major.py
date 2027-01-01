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
    from catalyst.events.history import ContractHistory

_DECISION_RE = re.compile(r"pdufa|target action date|goal date|advisory committee|adcomm?\b|decision|ruling|rule on")
_MONEY_KINDS = frozenset({EventKind.CONTRACT, EventKind.DEADLINE, EventKind.HEARING})


def is_tradable(md: MarketData, rate: float | None, cfg: EventsConfig) -> bool | None:
    """Société assez grosse et titre assez échangé ; None = données de marché manquantes."""
    bars = md.daily_bars()[-20:]
    if not md.market_cap or not rate or not bars:
        return None
    return md.market_cap * rate >= cfg.min_market_cap_usd and sum(b.v * b.c for b in bars) / len(bars) * rate >= cfg.min_dollar_volume_usd


def needs_judgement(kind: str, amount_usd: float | None) -> bool:
    """Contrat ou condition sans montant écrit : la règle chiffrée ne peut rien dire."""
    return not amount_usd and EventKind(kind) in (EventKind.CONTRACT, EventKind.DEADLINE)


def major_from_history(history: ContractHistory | None, daily_move: float | None, cfg: EventsConfig) -> bool:
    """Sans IA : majeur si l'action a nettement bougé aux contrats précédents, par rapport à un jour normal."""
    if history is None or history.measured < cfg.history_min_measured or not daily_move or history.median_size is None:
        return False
    return history.median_size >= cfg.history_min_move_ratio * daily_move


def is_major(kind: str, quote: str, amount_usd: float | None, md: MarketData, rate: float | None, cfg: EventsConfig) -> bool | None:
    """None = données de marché manquantes, impossible à juger pour l'instant."""
    event = EventKind(kind)
    if event is EventKind.REGULATORY:
        if not _DECISION_RE.search(fold(quote)):
            return False
    elif event not in _MONEY_KINDS or not amount_usd:
        return False
    tradable = is_tradable(md, rate, cfg)
    if not tradable:
        return tradable
    cap = md.market_cap * rate
    if event is EventKind.REGULATORY:
        return cap <= cfg.regulatory_max_cap_usd
    return amount_usd >= cfg.min_amount_usd or amount_usd / cap >= cfg.min_amount_to_cap
