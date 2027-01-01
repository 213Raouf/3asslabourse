"""Extraction déterministe des événements datés À VENIR (signature, décision, vote, échéance…) dans un texte.

Règle de base : une date n'est retenue que si elle est écrite noir sur blanc ET que la même phrase dit ce qui s'y passe.
Rien n'est deviné : la phrase source est conservée et affichée dans l'alerte.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from enum import Enum

from catalyst.extract.deterministic import strip_boilerplate
from catalyst.textutil import fold, normalize_ws


class EventKind(str, Enum):
    CONTRACT = "CONTRACT"
    REGULATORY = "REGULATORY"
    VOTE = "VOTE"
    HEARING = "HEARING"
    DEADLINE = "DEADLINE"
    CLOSING = "CLOSING"
    EARNINGS = "EARNINGS"
    CONFERENCE = "CONFERENCE"


@dataclass(frozen=True)
class UpcomingEvent:
    day: date
    kind: EventKind
    quote: str
    by: bool = False  # « au plus tard le » : peut tomber avant


_MONTHS = {
    "january": 1, "jan": 1, "janvier": 1, "february": 2, "feb": 2, "fevrier": 2, "march": 3, "mar": 3, "mars": 3,
    "april": 4, "apr": 4, "avril": 4, "may": 5, "mai": 5, "june": 6, "jun": 6, "juin": 6, "july": 7, "jul": 7, "juillet": 7,
    "august": 8, "aug": 8, "aout": 8, "september": 9, "sept": 9, "sep": 9, "septembre": 9, "october": 10, "oct": 10,
    "octobre": 10, "november": 11, "nov": 11, "novembre": 11, "december": 12, "dec": 12, "decembre": 12,
}  # fmt: skip
_M = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE_RE = re.compile(
    rf"\b(?P<m1>{_M})\.?\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?(?!\d)(?:,?\s+(?P<y1>20\d\d))?"
    rf"|\b(?P<d2>\d{{1,2}})(?:er)?\s+(?P<m2>{_M})\.?(?:\s+(?P<y2>20\d\d))?\b"
)
_BY_RE = re.compile(r"(?:\bby|no later than|on or before|\bbefore|prior to|\buntil|d'ici|au plus tard|avant)\s+(?:le\s+|the\s+)?(?:\w+day,?\s+)?$")

# Dates sans intérêt pour le cours : dividende, rediffusion, échéance d'une obligation, fin d'exercice…
_NOISE_RE = re.compile(
    r"dividend|dividende|distribution payable|replay|rediffusion|archived|holders? of record|record date|warrants?\b|notes due|"
    r"fiscal year end|year end(?:ed|ing)|quarter end(?:ed|ing)|exercice (?:clos|se terminant)|hold period|stock options?|"
    r"(?:months?|weeks?|days?|well) (?:ahead|in advance) of|"  # approuvé avant la date prévue : plus rien à attendre
    r"lead plaintiff|class action|securities fraud|severance|separation date|employment agreement|revocation right|"
    r"maturity|maturing|interest payment|registration (?:fee|deadline)|early.bird"
)
# Ordre = priorité : une phrase « vote … to approve the merger agreement » est un VOTE, pas une signature.
_KINDS: list[tuple[EventKind, re.Pattern[str]]] = [
    (EventKind.REGULATORY, re.compile(
        r"pdufa|target action date|goal date|advisory committee|adcomm?\b|"
        r"(?:fda|ema|nrc|ferc|fcc|health canada|sante canada|commission|regulator\w*)\b.{0,80}\b(?:decision|decide|ruling|rule on|approv\w+|decision)|"
        r"(?:decision|ruling)\b.{0,60}\b(?:fda|ema|nrc|ferc|fcc|health canada|sante canada|commission)")),
    (EventKind.EARNINGS, re.compile(
        r"(?:report|release|announce|publish|publier|issue|discuss)\w*\b.{0,80}\b(?:financial results|earnings|quarter(?:ly)? results|resultats)|"
        r"(?:results|earnings|resultats)\b.{0,60}\b(?:conference call|webcast)")),
    (EventKind.VOTE, re.compile(
        r"special meeting|extraordinary (?:general )?meeting|assemblee (?:extraordinaire|speciale)|"
        r"(?:will|to|scheduled to|expected to) vote\b|referendum|vote (?:is )?(?:scheduled|set|expected|planned)")),
    (EventKind.HEARING, re.compile(
        r"\bhearing\b|public meeting|(?:city council|commissioners?(?: court)?|board of regents|planning commission)\b.{0,80}\b(?:meet\w*|consider|agenda)|"
        r"\btrial\b.{0,40}\b(?:begin|start|set|scheduled)|audience publique|conseil municipal")),
    # Conséquence si la condition n'est pas remplie (prêt à rembourser, client qui part) : une échéance, pas une signature
    (EventKind.DEADLINE, re.compile(
        r"(?:has|have) not (?:received|been)|shall (?:prepay|repay)|event of default|may terminate|right to terminate|peut resilier")),
    (EventKind.CONTRACT, re.compile(
        r"(?:execut|sign|finali[sz]|enter(?:ing)? into|award|select|accept|negotiat|conclu|attribu|octro)\w*\b.{0,120}\b"
        r"(?:agreement|contract|award|grant|lease|order|tender|bidder|supplier|contrat|entente|subvention|accord)|"
        r"(?:agreement|contract|award|grant|lease|tender|bids?|contrat|entente|subvention|accord|appel d'offres)\b.{0,120}\b"
        r"(?:execut|sign|finali[sz]|award|announc|decision|due|attribu|conclu)")),
    (EventKind.DEADLINE, re.compile(
        r"deadline|outside date|may terminate|right to terminate|termination (?:date|right)|expir\w+|exclusivity|event of default|"
        r"must (?:close|be (?:completed|satisfied))|date limite|echeance|peut resilier")),
    (EventKind.CLOSING, re.compile(r"(?:expected|anticipated|scheduled) to (?:close|be completed|commence|begin)|closing (?:is|of)\b|cloture")),
    (EventKind.CONFERENCE, re.compile(
        r"(?:present|participat|speak|attend|exhibit|showcas)\w*\b.{0,120}\b(?:conference|summit|symposium|forum|expo|congress|meeting)|"
        r"fireside chat|investor day|annual (?:general )?meeting|assemblee (?:generale )?annuelle|conference")),
]  # fmt: skip

_ABBREV_RE = re.compile(r"\b(Inc|Corp|Ltd|Co|No|St|Dr|Mr|Ms|U\.S|a\.m|p\.m|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\.(?=\s)")
_SENTENCE_RE = re.compile(r"(?<=[.!?;])\s+(?=[A-ZÀ-Ý«“\"•])")
_GLUED_RE = re.compile(r"(?<=[a-z0-9)])\.(?=[A-Z][a-z])")  # « January 29, 2027.Forward-Looking » (HTML de la SEC)
_DOT = "\u2024"  # point protégé


def sentences(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        line = _GLUED_RE.sub(". ", normalize_ws(line))
        if line:
            out += [s.replace(_DOT, ".") for s in _SENTENCE_RE.split(_ABBREV_RE.sub(lambda m: m.group(1) + _DOT, line))]
    return out


def _to_date(m: re.Match[str], today: date) -> date | None:
    month = _MONTHS[m.group("m1") or m.group("m2")]
    day = int(m.group("d1") or m.group("d2"))
    year = m.group("y1") or m.group("y2")
    try:
        if year:
            return date(int(year), month, day)
        found = date(today.year, month, day)
        # « January 6 » écrit en décembre = l'année suivante ; « December 10 » écrit le 12 décembre = déjà passé
        return found if (today - found).days < 180 else date(today.year + 1, month, day)
    except ValueError:
        return None


def _excerpt(sentence: str, position: float, width: int = 420) -> str:
    """Passage autour de la date quand la phrase est très longue (listes et diapositives des dépôts SEC)."""
    if len(sentence) <= width:
        return sentence
    start = min(max(0, int(position * len(sentence)) - width * 2 // 3), len(sentence) - width)
    return ("…" if start else "") + sentence[start : start + width].strip() + ("…" if start + width < len(sentence) else "")


def classify(folded: str) -> EventKind | None:
    return next((kind for kind, pattern in _KINDS if pattern.search(folded)), None)


def extract_events(text: str, today: date, horizon_days: int = 120) -> list[UpcomingEvent]:
    """Événements datés strictement après `today` (date de publication), un seul par (date, type), dans l'ordre des dates."""
    found: dict[tuple[date, EventKind], UpcomingEvent] = {}
    for sentence in sentences(strip_boilerplate(text)):
        folded = fold(sentence)
        if len(folded) > 1500 or _NOISE_RE.search(folded):
            continue
        matches = [(m, d) for m in _DATE_RE.finditer(folded) if (d := _to_date(m, today)) and 0 < (d - today).days <= horizon_days]
        kind = classify(folded) if matches else None
        if kind is None:
            continue
        for m, day in matches:
            event = UpcomingEvent(day=day, kind=kind, quote=_excerpt(sentence, m.start() / len(folded)), by=bool(_BY_RE.search(folded[: m.start()])))
            found.setdefault((day, kind), event)
    return sorted(found.values(), key=lambda e: (e.day, e.kind.value))
