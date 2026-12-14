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
    EventType.STRATEGIC_REVIEW: "Examen stratégique (annoncé par la société)",
    EventType.REGULATORY_APPROVAL: "Approbation d'un produit (FDA, EMA, Santé Canada…)",
    EventType.REGULATORY_MILESTONE: "Étape réglementaire (pas une approbation)",
    EventType.PERMIT: "Permis / autorisation administrative (forage, levé, bail minier…)",
    EventType.CLINICAL_RESULT: "Résultats d'essai clinique",
    EventType.SHAREHOLDER_VOTE: "Vote / formalité d'un deal déjà annoncé",
    EventType.CORPORATE_ACTION: "Opération sur le capital ou événement corporatif",
    EventType.ACTIVISM: "Activisme (opinion d'un actionnaire, pas une décision)",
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
# Codes de halt Nasdaq Trader (les plus fréquents)
HALT_CODE_LABELS = {
    "T1": "nouvelle en attente de publication",
    "T2": "nouvelle publiée, cotation encore suspendue",
    "T3": "nouvelle publiée, heure de reprise annoncée",
    "T12": "informations demandées par la bourse",
    "H10": "suspension par la SEC",
    "H4": "non-conformité aux règles de cotation",
    "LUDP": "pause de volatilité (limite haut/bas)",
    "M": "pause de volatilité",
}


def halt_code_label(code: str | None) -> str:
    if not code:
        return ""
    return f"{code} = {HALT_CODE_LABELS[code]}" if code in HALT_CODE_LABELS else code


def cap_bucket(mcap_usd: float | None) -> tuple[str, str]:
    """(pastille, lecture) selon la capitalisation : sert à juger si une nouvelle PEUT faire bouger le titre."""
    if mcap_usd is None:
        return "❔", "capitalisation inconnue"
    if mcap_usd < 300e6:
        return "🟢", "micro/small cap : une seule nouvelle peut faire bouger le titre de plusieurs dizaines de %"
    if mcap_usd < 2e9:
        return "🟢", "small/mid cap : une grosse nouvelle peut encore faire bouger fortement"
    if mcap_usd < 10e9:
        return "🟡", "mid/large cap : il faut une nouvelle majeure pour la société"
    return "🔴", "grosse cap : une nouvelle isolée la fait rarement bouger de plus de quelques %"
SOURCE_LABELS = {
    "cnw_en": "Cision (CNW)",
    "cnw_fr": "Cision (CNW)",
    "globenewswire_public": "GlobeNewswire",
    "prnewswire": "PR Newswire",
    "newsfile": "Newsfile",
}


def source_label(source: str) -> str:
    if source in SOURCE_LABELS:
        return SOURCE_LABELS[source]
    for prefix, label in (("prnewswire", "PR Newswire"), ("globenewswire", "GlobeNewswire"), ("newsfile", "Newsfile"),
                          ("thenewswire", "TheNewswire"), ("cnw", "Cision (CNW)")):  # fmt: skip
        if source.startswith(prefix):
            return label
    return source


PROFILE_LABELS = {
    "SUR": "🎯 SÛR",
    "PROBABLE": "✅ PROBABLE",
    "PARI": "🎲 PARI",
    "FAIBLE": "· faible",
}


def certitude_label(value: float | None) -> str:
    if value is None:
        return "n/d"
    if value >= 0.7:
        return "élevée"
    if value >= 0.5:
        return "moyenne"
    return "faible"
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
