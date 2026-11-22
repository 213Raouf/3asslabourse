"""Mise en forme française des nombres et des libellés."""

from __future__ import annotations

from datetime import datetime

from catalyst.models import EventType, Firmness, HaltStatus, PricedIn
from catalyst.timeutil import ET, ensure_utc

EVENT_LABELS = {
    EventType.CONTRACT_WIN: "Contrat",
    EventType.TAKEOVER_TARGET: "Offre d'achat (société ciblée)",
    EventType.ACQUISITION: "Acquisition (société acheteuse)",
    EventType.MERGER: "Fusion",
    EventType.STRATEGIC_REVIEW: "Examen stratégique",
    EventType.REGULATORY_APPROVAL: "Approbation réglementaire",
    EventType.FINANCING: "Financement (dilutif)",
    EventType.EARNINGS: "Résultats",
    EventType.OTHER: "Autre",
}
FIRMNESS_LABELS = {
    Firmness.DEFINITIVE: "ferme / définitif",
    Firmness.FRAMEWORK_OR_UP_TO: "« jusqu'à » / options / accord-cadre",
    Firmness.LOI_MOU: "lettre d'intention / non contraignant",
    Firmness.PREFERRED_BIDDER: "soumissionnaire privilégié (pas encore signé)",
    Firmness.RUMOR: "rumeur",
    Firmness.UNKNOWN: "non précisée",
}
PRICED_IN_LABELS = {
    PricedIn.FRESH: "frais",
    PricedIn.PARTIAL: "partiellement intégré",
    PricedIn.PRICED_IN: "déjà intégré",
    PricedIn.UNKNOWN: "inconnu",
}
HALT_LABELS = {HaltStatus.HALTED: "EN COURS", HaltStatus.NOT_HALTED: "non", HaltStatus.UNKNOWN: "inconnu"}
SOURCE_LABELS = {
    "cnw_en": "Cision (CNW)",
    "cnw_fr": "Cision (CNW)",
    "globenewswire_public": "GlobeNewswire",
    "prnewswire": "PR Newswire",
    "newsfile": "Newsfile",
}


def source_label(source: str) -> str:
    return SOURCE_LABELS.get(source, source)
_MONTHS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]


def fr_number(value: float, decimals: int) -> str:
    text = f"{value:,.{decimals}f}"
    return text.replace(",", " ").replace(".", ",")


def fmt_money(value: float | None, currency: str | None = None) -> str:
    if value is None:
        return "n/d"
    a = abs(value)
    if a >= 1e9:
        text = fr_number(value / 1e9, 2) + " G"
    elif a >= 1e6:
        text = fr_number(value / 1e6, 1) + " M"
    elif a >= 1e3:
        text = fr_number(value / 1e3, 0) + " k"
    else:
        text = fr_number(value, 2)
    return f"{text} {currency}" if currency else text


def fmt_price(value: float | None) -> str:
    if value is None:
        return "n/d"
    return fr_number(value, 4 if abs(value) < 1 else 2)


def fmt_pct(value: float | None, signed: bool = True) -> str:
    if value is None:
        return "n/d"
    text = f"{value * 100:+.1f}" if signed else f"{value * 100:.1f}"
    return text.replace(".", ",") + " %"


def fmt_time_et(dt: datetime | None) -> str:
    if dt is None:
        return "heure inconnue"
    local = ensure_utc(dt).astimezone(ET)
    return f"{local.day} {_MONTHS[local.month - 1]} {local.year} à {local:%H:%M} HE"


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "n/d"
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h".replace(".", ",")
