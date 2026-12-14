"""Extraction déterministe (regex) : la couche « vérité terrain » contre laquelle le LLM est contrôlé.

Tout ce qui est extrait ici provient littéralement du texte : ticker, montants, devise, durée,
prix par action, indices de fermeté et de dilution, type d'événement probable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from catalyst.models import EventType, Extraction, Firmness, Flag, Listing, NewsItem
from catalyst.textutil import fold, normalize_ws

# ---------------------------------------------------------------------------
# Tickers
# ---------------------------------------------------------------------------

_EXCH = (
    r"(?i:(?P<exch>"
    r"TSX[\s.\-]?V(?:enture)?(?:\s+Exchange)?|Bourse\s+de\s+croissance\s+TSX|Bourse\s+de\s+Toronto|TSX|"
    r"CSE|Canadian\s+Securities\s+Exchange|NEO|Cboe\s+Canada|CBOE\s*CA|"
    r"NASDAQ(?:\s*(?:GS|GM|CM|Global\s+Select|Global\s+Market|Capital\s+Market))?|"
    r"NYSE\s+American|NYSE\s+MKT|NYSE\s+Arca|NYSE|"
    r"OTCQX|OTCQB|OTC\s+Pink|OTC(?:\s+Markets)?"
    r"))"
)
TICKER_RE = re.compile(_EXCH + r"\s*[:：]\s*(?P<sym>[A-Z][A-Z0-9]{0,5}(?:[.\-][A-Z0-9]{1,3})?)(?![A-Za-z0-9])")

_YAHOO_SUFFIX = {"TSX": ".TO", "TSXV": ".V", "CSE": ".CN", "CBOE_CA": ".NE"}


def canonical_exchange(raw: str) -> str | None:
    r = fold(raw).replace(" ", "").replace("-", "").replace(".", "")
    if r.startswith("tsxv") or "venture" in r or "croissance" in r:
        return "TSXV"
    if r in {"tsx", "boursedetoronto"}:
        return "TSX"
    if r.startswith("cse") or r.startswith("canadiansecurities"):
        return "CSE"
    if r == "neo" or r.startswith("cboe"):
        return "CBOE_CA"
    if r.startswith("nasdaq"):
        return "NASDAQ"
    if r.startswith("nyseamerican") or r.startswith("nysemkt"):
        return "NYSE_AMERICAN"
    if r.startswith("nyse"):
        return "NYSE"
    if r.startswith("otc"):
        return "OTC"
    return None


def yahoo_symbol(exchange: str, symbol: str) -> str:
    return symbol.replace(".", "-") + _YAHOO_SUFFIX.get(exchange, "")


_GROUP_SEPARATOR_RE = re.compile(r"^[\s,;/|()\-–]{0,12}$")


def find_listing_groups(text: str) -> list[list[tuple[Listing, int]]]:
    """Regroupe les cotations adjacentes : « (TSX: T, NYSE: TU) » ou « (TSX: DRX) (OTCQX: ADFJF) » = une société.

    Deux cotations séparées par autre chose que de la ponctuation (« … (NASDAQ: QTZ) and BigCo (NYSE: BIG) »)
    appartiennent à deux sociétés différentes.
    """
    groups: list[list[tuple[Listing, int]]] = []
    last_end: int | None = None
    for m in TICKER_RE.finditer(text):
        exch = canonical_exchange(m.group("exch"))
        if exch is None:
            continue
        sym = m.group("sym")
        listing = Listing(exchange=exch, symbol=sym, yahoo_symbol=yahoo_symbol(exch, sym))
        adjacent = last_end is not None and bool(_GROUP_SEPARATOR_RE.match(text[last_end : m.start()]))
        if groups and adjacent:
            if all(existing.yahoo_symbol != listing.yahoo_symbol for existing, _ in groups[-1]):
                groups[-1].append((listing, m.start()))
        else:
            groups.append([(listing, m.start())])
        last_end = m.end()
    return groups


def choose_listing(listings: list[Listing], priority: list[str]) -> Listing | None:
    if not listings:
        return None
    rank = {exch: i for i, exch in enumerate(priority)}
    return min(listings, key=lambda li: rank.get(li.exchange, len(rank)))


# ---------------------------------------------------------------------------
# Nom de la société (ligne de date des fils de presse)
# ---------------------------------------------------------------------------

DATELINE_RE = re.compile(
    r"(?:/\s*CNW(?:\s+Telbec)?\s*/|/\s*Canada\s+NewsWire\s*/|\(GLOBE\s+NEWSWIRE\)|/\s*PRNewswire(?:-[A-Za-z]+)?\s*/|"
    r"\(Newsfile\s+Corp\.[^)]*\)|\(BUSINESS\s+WIRE\)|\(ACCESSWIRE\)|/\s*ACCESSWIRE\s*/|"
    # « VANCOUVER – TheNewswire - November 26, 2026 (TSXV: PINN) » et « POTOMAC, MD / ACCESS Newswire / Nov 23, 2026 / »
    r"[-–—]\s*TheNewswire\b|/\s*ACCESS\s+Newswire\s*/(?:\s*[A-Z][a-z]{2,8}\.?\s+\d{1,2},\s+\d{4}\s*/)?)"
    r"\s*(?:[-–—]+\s*)?",
    re.IGNORECASE,
)


_LEADING_DATE_RE = re.compile(
    r"^(?:[A-Z][a-z]{2,8}\.? \d{1,2}, \d{4}|\d{1,2}(?:er)? [a-zéû]{3,9}\.? \d{4})(?: \d{1,2}:\d{2}(?: ET)?)?"
    r"(?:\s*[-–—]+\s*|\s*$)"
)


def extract_company(text: str, issuer_pos: int | None) -> str | None:
    if issuer_pos is None:
        return None
    paren = text.rfind("(", max(0, issuer_pos - 3), issuer_pos + 1)
    if paren == -1:
        # Ticker hors parenthèses (« Sanofi is listed on EURONEXT: SAN and NASDAQ: SNY », « …40 countries. NYSE: AMCR ») :
        # ce qui précède est une phrase, pas un nom. Mieux vaut « nom inconnu » qu'un faux nom (faux TICKER_UNCERTAIN).
        return None
    end = paren
    start = max(0, end - 200)
    segment = text[start:end]
    dateline = None
    for m in DATELINE_RE.finditer(segment):
        dateline = m
    if dateline:
        segment = segment[dateline.end() :]
    else:
        newline = segment.rfind("\n")
        if newline != -1:
            segment = segment[newline + 1 :]
    segment = re.sub(r"\([^()]*\)", " ", segment)  # (« ADF » ou la « Société »)
    segment = normalize_ws(segment).strip(" ,;:-–—\"'«»")
    # « -- November 24, 2026 - PolyPid Ltd. » : date répétée après la ligne de date du fil
    segment = _LEADING_DATE_RE.sub("", segment).strip(" ,;:-–—\"'«»")
    words = segment.split()
    if not words:
        return None
    if len(words) > 8:
        words = words[-6:]
    return " ".join(words)


# ---------------------------------------------------------------------------
# Montants
# ---------------------------------------------------------------------------

_SCALE = r"(?:(?i:trillions?|billions?|milliards?|millions?|thousands?|bn|mm|mln|mio)|[BMGKk])"
_PREFIX_CUR = r"(?:US\s?\$|U\.S\.\s?\$|USD\s?\$?|CAN\s?\$|CAD\s?\$?|CA\$|C\s?\$|CDN\s?\$|Cdn\s?\$|AU\$|A\$|AUD\s?\$?|€|EUR\s?|£|GBP\s?|\$)"
_NUM_EN = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_NUM_FR = r"\d{1,3}(?:[   ]\d{3})+(?:,\d+)?|\d+(?:,\d+)?"

MONEY_PREFIX_RE = re.compile(
    rf"(?P<cur>{_PREFIX_CUR})\s?(?P<num>{_NUM_EN})(?:\s?(?P<scale>{_SCALE})(?![A-Za-z]))?"
)
MONEY_SUFFIX_RE = re.compile(
    rf"(?<![\d,.])(?P<num>{_NUM_FR})[   ]?(?:(?P<scale>{_SCALE})[   ]?)?(?:de\s+)?"
    r"(?P<cur>\$[   ]?(?:US|CA|CAN)\b|\$|(?i:dollars?)(?:\s+(?i:am[ée]ricains|canadiens|US|CA))?|USD|CAD)"
    r"(?![A-Za-z])"
)

_SCALE_VALUES = {
    "trillion": 1e12, "trillions": 1e12,
    "b": 1e9, "bn": 1e9, "billion": 1e9, "billions": 1e9, "milliard": 1e9, "milliards": 1e9, "g": 1e9,
    "m": 1e6, "mm": 1e6, "mln": 1e6, "mio": 1e6, "million": 1e6, "millions": 1e6,
    "k": 1e3, "thousand": 1e3, "thousands": 1e3,
}  # fmt: skip

_PER_SHARE_RE = re.compile(
    r"^\s*(?:\(?[A-Z]{3}\)?\s*)?(?:in\s+cash\s+|cash\s+|en\s+esp[eè]ces\s+)?"
    # « $0.15 per NFT Unit », « $0.105 per FT Unit », « $2.19 per Consideration Share » : prix unitaires, pas des montants
    r"(?:per|for\s+each|a|each)\s+(?:[\w-]+\s+){0,2}(?:shares?|units?|warrants?|subscription\s+receipts?)\b"
    r"|^\s*(?:en\s+esp[eè]ces\s+)?par\s+(?:[\w-]+\s+){0,2}(?:actions?|unit[ée]s?|bons?)\b",
    re.IGNORECASE,
)
# Prix d'une unité physique (« US$7/MMbtu », « US$200/lb », « $2,400 per ounce ») ou valeur nominale : pas un montant.
_UNIT_PRICE_AFTER_RE = re.compile(
    r"^\s*(?:(?:/\s*|per\s+|a\s+|par\s+)(?:lbs?|pounds?|oz|ounces?|onces?|t|tonnes?|tons?|mt|dmt|wmt|mmbtu|mcf|bbls?|"
    r"barrels?|boe|mwh|kwh|gj|gallons?|litres?|liters?|carats?|g|grams?)(?![a-z])|par\s+value)",  # « /Mcf3 » (note)
    re.IGNORECASE,
)
# « closing share price of $37.81 », « exercise price of $0.25 », « par value of each share will increase from US$0.04 »
_UNIT_PRICE_BEFORE_RE = re.compile(
    r"(?:(?:share|stock|closing|trading|exercise|issue|offering|conversion|strike|subscription|unit)\s+price"
    r"(?:\s+(?:of|at|was|is))?|par\s+value[^.$]{0,60}?(?:from|of|at|to))\s*$",
    re.IGNORECASE,
)
_TRUNCATED_AFTER_RE = re.compile(r"^\s*(?:\.\.\.|…)")  # résumé RSS coupé au milieu du montant (« $1.8... »)
MIN_PRIMARY_AMOUNT = 10_000.0  # sous ce seuil, ce n'est jamais la valeur d'un contrat ou d'une transaction

DOC_USD_RE = re.compile(
    r"(?:amounts?\s+(?:are\s+)?(?:expressed\s+|stated\s+|presented\s+)?in\s+(?:U\.?S\.?\s+dollars|USD)|"
    r"(?:expressed|stated)\s+in\s+U\.?S\.?\s+dollars|en\s+dollars\s+am[ée]ricains)",
    re.IGNORECASE,
)
DOC_CAD_RE = re.compile(
    r"(?:amounts?\s+(?:are\s+)?(?:expressed\s+|stated\s+|presented\s+)?in\s+Canadian\s+dollars|"
    r"(?:expressed|stated)\s+in\s+Canadian\s+dollars|en\s+dollars\s+canadiens)",
    re.IGNORECASE,
)

_POSITIVE_CONTEXT = (
    "contract", "valued", "value", "worth", "award", "order", "agreement", "transaction", "deal", "aggregate",
    "purchase price", "consideration", "backlog", "contrat", "valeur", "commande", "entente", "contrepartie",
    "octroi", "mandat",
)  # fmt: skip
_NEGATIVE_CONTEXT = (
    "revenue", "sales", "financing", "offering", "placement", "loan", "credit facility", "debt", "notes due",
    "market capitalization", "cash on hand", "net loss", "net income", "ebitda", "chiffre d'affaires",
    "revenus", "financement", "pret", "dette", "capitalisation", "perte nette", "benefice net", "dividend",
    "dividende", "termination fee", "frais de resiliation", "break fee",
    # taille d'un marché citée en introduction (« the global elderly care market was valued at US$1.93 trillion »)
    "market size", "market is", "market was", "market to reach", "expected to reach", "projected to reach", "cagr",
    "taille du marche", "le marche",
)  # fmt: skip
_OFFER_CONTEXT = (
    "offer", "acquire", "consideration", "receive", "cash", "purchase", "offre", "recevr", "acquer", "especes",
    "contrepartie",
)  # fmt: skip


@dataclass
class MoneyMention:
    value: float
    currency: str | None  # None = « $ » ambigu
    raw: str
    start: int
    end: int
    per_share: bool
    context: str  # replié (minuscules, sans accents)
    score: float = 0.0
    unit_price: bool = False  # prix d'une unité physique, d'une action citée en passant, valeur nominale

    @property
    def is_amount(self) -> bool:
        """Peut être la valeur d'un contrat / d'une transaction (ni prix par action, ni prix unitaire)."""
        return not self.per_share and not self.unit_price


def resolve_currency(token: str) -> str | None:
    t = fold(token).replace(" ", "").replace(".", "")
    if t in {"us$", "usd", "usd$", "$us", "dollarsus"} or "americain" in t:
        return "USD"
    if t in {"c$", "ca$", "can$", "cad", "cad$", "cdn$", "$ca", "$can", "dollarsca"} or "canadien" in t:
        return "CAD"
    if t in {"a$", "au$", "aud", "aud$"}:
        return "AUD"
    if t in {"€", "eur"}:
        return "EUR"
    if t in {"£", "gbp"}:
        return "GBP"
    return None


def _parse_number(num: str, french: bool) -> float | None:
    s = num.replace(" ", "").replace(" ", "")
    if french:
        s = s.replace(" ", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def _scale_value(scale: str | None) -> float:
    if not scale:
        return 1.0
    return _SCALE_VALUES.get(scale.lower(), 1.0)


def find_money(text: str) -> list[MoneyMention]:
    mentions: list[MoneyMention] = []
    taken: list[tuple[int, int]] = []

    def overlaps(a: int, b: int) -> bool:
        return any(a < e and s < b for s, e in taken)

    for regex, french in ((MONEY_PREFIX_RE, False), (MONEY_SUFFIX_RE, True)):
        for m in regex.finditer(text):
            if overlaps(m.start(), m.end()):
                continue
            number = _parse_number(m.group("num"), french)
            if number is None:
                continue
            value = number * _scale_value(m.group("scale"))
            if value <= 0:
                continue
            after = text[m.end() : m.end() + 40]
            if not m.group("scale") and _TRUNCATED_AFTER_RE.match(after):
                continue  # « $1.8... » : l'échelle (« million ») a été coupée avec le résumé
            before = text[max(0, m.start() - 90) : m.start()]
            context = fold(text[max(0, m.start() - 90) : m.end() + 60])
            mentions.append(
                MoneyMention(
                    value=value,
                    currency=resolve_currency(m.group("cur")),
                    raw=m.group(0),
                    start=m.start(),
                    end=m.end(),
                    per_share=bool(_PER_SHARE_RE.search(after)),
                    context=context,
                    unit_price=bool(_UNIT_PRICE_AFTER_RE.search(after) or _UNIT_PRICE_BEFORE_RE.search(before)),
                )
            )
            taken.append((m.start(), m.end()))
    mentions.sort(key=lambda mm: mm.start)
    return mentions


def score_mentions(mentions: list[MoneyMention], text_len: int, title_len: int) -> None:
    for mm in mentions:
        before = mm.context[: max(0, len(mm.context) - 60)]
        score = 0.0
        if mm.start < title_len:
            score += 3
        if any(w in mm.context for w in _POSITIVE_CONTEXT):
            score += 2
        if any(w in before for w in _NEGATIVE_CONTEXT):
            score -= 3
        score += 1.0 - (mm.start / max(text_len, 1))
        mm.score = score


def choose_primary(mentions: list[MoneyMention]) -> MoneyMention | None:
    candidates = [m for m in mentions if m.is_amount and m.value >= MIN_PRIMARY_AMOUNT and m.score >= 0.5]
    if not candidates:
        return None
    return max(candidates, key=lambda m: (m.score, -m.start))


_FINANCING_WORDS = ("offering", "placement", "private", "prospectus", "financing", "financement")
# « each share … will be converted into the right to receive $20.35 in cash » : prix par action sans « per share »
_RECEIVE_PER_SHARE_RE = re.compile(r"(?:right to receive|each (?:\w+ ){0,4}share\w*[^.]{0,120}receive)\W*$")


def choose_offer_price(mentions: list[MoneyMention]) -> MoneyMention | None:
    per_share = [m for m in mentions if m.per_share and not m.unit_price]
    for mm in per_share:
        if any(w in mm.context for w in _OFFER_CONTEXT) and not any(w in mm.context for w in _FINANCING_WORDS):
            return mm
    for mm in mentions:
        if mm.unit_price:
            continue
        before = mm.context[: max(0, len(mm.context) - 60 - len(mm.raw))]
        if mm.value < 10_000 and _RECEIVE_PER_SHARE_RE.search(before) and not any(w in mm.context for w in _FINANCING_WORDS):
            return mm
    return None


# ---------------------------------------------------------------------------
# Durée
# ---------------------------------------------------------------------------

_NUM_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "twelve": 12, "fifteen": 15, "twenty": 20, "un": 1, "une": 1, "deux": 2, "trois": 3,
    "quatre": 4, "cinq": 5, "sept": 7, "huit": 8, "neuf": 9, "dix": 10, "douze": 12, "quinze": 15, "vingt": 20,
}  # fmt: skip
_N = r"(?P<n>\d+(?:[.,]\d+)?|" + "|".join(sorted(_NUM_WORDS, key=len, reverse=True)) + r")"

DURATION_RES = [
    re.compile(
        r"(?:over|for|during|spanning|across|covering|term of)\s+(?:a\s+(?:period|term)\s+of\s+)?"
        r"(?:approximately\s+|about\s+|up\s+to\s+|the\s+next\s+)?" + _N + r"(?:\s|-)+(?P<unit>years?|months?)\b"
    ),
    re.compile(_N + r"[\s-](?P<unit>year|month)s?\s+(?:contract|agreement|term|deal|period|program|extension|supply|service)"),
    re.compile(
        r"(?:sur|pendant|d'une duree de|pour une duree de|duree de)\s+(?:une\s+periode\s+de\s+)?(?:environ\s+)?"
        + _N + r"\s+(?P<unit>ans?|annees?|mois)\b"
    ),
]  # fmt: skip
DURATION_UNTIL_RE = re.compile(r"(?:through|until|ending in|jusqu'en|jusqu'a la fin de|jusqu'a)\s+(?:the end of\s+)?(?P<year>20\d\d)\b")
MULTI_YEAR_RE = re.compile(r"multi-?year|pluriannuel")


def _to_number(token: str) -> float | None:
    if token in _NUM_WORDS:
        return float(_NUM_WORDS[token])
    try:
        return float(token.replace(",", "."))
    except ValueError:
        return None


def find_duration(folded_text: str, pub_year: int | None, pub_month: int | None) -> tuple[float | None, list[str]]:
    flags: list[str] = []
    for regex in DURATION_RES:
        m = regex.search(folded_text)
        if m:
            n = _to_number(m.group("n"))
            if n:
                unit = m.group("unit")
                months = n if unit.startswith("mo") else n * 12
                return months, flags
    m = DURATION_UNTIL_RE.search(folded_text)
    if m and pub_year:
        year = int(m.group("year"))
        months = (year - pub_year) * 12 + (12 - (pub_month or 6))
        if 0 < months <= 360:
            return float(months), flags
    if MULTI_YEAR_RE.search(folded_text):
        flags.append(Flag.MULTI_YEAR_UNSPECIFIED)
    return None, flags


# ---------------------------------------------------------------------------
# Fermeté, dilution, type d'événement (sur texte replié)
# ---------------------------------------------------------------------------

FIRMNESS_PATTERNS: dict[Firmness, re.Pattern[str]] = {
    Firmness.RUMOR: re.compile(
        r"\b(?:reportedly|according to (?:people|sources|persons)|rumou?rs?|speculation|people familiar|"
        r"selon des sources|rumeurs?)\b"
    ),
    Firmness.LOI_MOU: re.compile(
        r"\b(?:letter of intent|loi|memorandum of understanding|mou|non-binding|term sheet|"
        r"lettre d'intention|protocole d'entente|non contraignant\w*)\b"
    ),
    Firmness.PREFERRED_BIDDER: re.compile(
        r"\b(?:preferred (?:bidder|proponent)|selected as (?:the )?preferred|soumissionnaire privilegie|"
        r"promoteur privilegie)\b"
    ),
    Firmness.FRAMEWORK_OR_UP_TO: re.compile(
        r"\b(?:framework agreement|master (?:service|supply|services) agreement|idiq|standing offer|"
        r"including (?:all )?options|if all options are exercised|accord-cadre|offre a commandes)\b"
    ),
    Firmness.DEFINITIVE: re.compile(
        r"\b(?:definitive (?:(?:\w+ ){0,2}agreement|arrangement agreement|merger agreement)|"
        r"signed (?:a|an) (?:\w+ ){0,3}(?:contract|agreement)|"
        r"(?:has been|was|been) awarded|awarded (?:a|an|the) (?:\w+ )?contract|purchase orders?|firm orders?|"
        r"entente definitive|convention d'arrangement|a obtenu (?:un|une) (?:\w+ )?(?:contrat|commande)|"
        r"s'est vu (?:octroyer|attribuer)|contrat ferme|commande ferme|"
        # accord de fusion SIGNÉ (« Under the terms of the merger agreement, Sanofi will acquire… » : INSM, 24/11)
        r"(?:under|pursuant to) the (?:terms of the )?(?:merger|arrangement|purchase|combination) agreement|"
        r"(?:entered|enters|has entered) into (?:a|an) (?:\w+ ){0,3}(?:merger|arrangement|purchase|combination) agreement|"
        r"agreement and plan of merger)\b"
    ),
}
_UP_TO_RE = re.compile(r"(?:up to|jusqu'a|potential(?:ly)?|valeur potentielle|could reach|pourrait atteindre)\s*$")

DILUTION_RE = re.compile(
    r"\b(?:bought deal|private placement|public offering|prospectus offering|brokered (?:private )?(?:placement|offering)|"
    r"non-brokered|flow-through|at-the-market|atm (?:equity )?program|share purchase warrants?|warrants? to purchase|"
    r"placement prive|prise ferme|appel public a l'epargne|bons de souscription|accreditif)\b"
)

# ---------------------------------------------------------------------------
# Texte utile : on retire le paragraphe « À propos de… » et les mentions légales
# ---------------------------------------------------------------------------
# Ces sections décrivent la société en général (« le premier collyre approuvé par la FDA… ») et faisaient
# classer une simple annonce de conférences comme une « approbation réglementaire ».
BOILERPLATE_RE = re.compile(
    r"(?im)^[\s*•\-]{0,4}(?:about\s+\S[^\n]{0,90}|[àa]\s+propos\s+d[^\n]{0,90}|forward[- ]looking\s+(?:statements?|information)[^\n]{0,60}|"
    r"cautionary\s+(?:note|statement)[^\n]{0,60}|safe\s+harbor[^\n]{0,60}|[ée]nonc[ée]s\s+prospectifs[^\n]{0,60}|"
    r"mise\s+en\s+garde[^\n]{0,60}|information\s+prospective[^\n]{0,60}|media\s+contacts?|investor\s+contacts?|"
    r"contacts?\s+(?:m[ée]dias|investisseurs))\s*:?\s*$"
)


def strip_boilerplate(text: str, min_pos: int = 200) -> str:
    """Coupe le texte à la première section « À propos / Énoncés prospectifs / Contacts » (après le début)."""
    for m in BOILERPLATE_RE.finditer(text):
        if m.start() >= min_pos:
            return text[: m.start()]
    return text


# ---------------------------------------------------------------------------
# Type d'événement (sur texte replié). Le TITRE est analysé d'abord, pour tous les types,
# puis le début du communiqué seulement si le titre ne dit rien.
# ---------------------------------------------------------------------------
_REGULATOR = (
    r"(?:u\.?s\.? )?(?:fda|food and drug administration|ema|european medicines agency|european commission|chmp|"
    r"health canada|sante canada|mhra|pmda|nmpa|ansm|tga|anvisa|swissmedic)"
)
_APPROVAL_RES = [
    re.compile(r"\b" + _REGULATOR + r"(?!-approv)\b[^.;:]{0,40}?\b(?:approv\w*|clear(?:s|ed|ance)|grants? (?:\w+ ){0,2}authori[sz]ation)"),
    re.compile(r"\b(?:approv\w*|clearance|authori[sz]ation)\b[^.;:]{0,30}?\b(?:by|from|of) (?:the )?" + _REGULATOR + r"\b"),
    re.compile(r"\b(?:approbation|autorisation|homologation)\b[^.;:]{0,30}?\b(?:de|par) (?:la |l'|le )?" + _REGULATOR + r"\b"),
    re.compile(r"\b" + _REGULATOR + r"\b[^.;:]{0,30}?\b(?:approuve|autorise|homologue)\w*"),
    re.compile(
        r"\b(?:receives?|obtains?|secures?|granted|wins?) (?:\w+ ){0,3}(?:regulatory|marketing|conditional|final regulatory) "
        r"(?:approval|authori[sz]ation|clearance)"
    ),
    re.compile(r"\b510\(k\) clearance|\bde novo (?:classification|authori[sz]ation)|\bce mark\b"),
]
# Permis et autorisations ADMINISTRATIVES (juniors minières / énergie) : type PERMIT, à part des approbations de produits.
# Avant le 26/11 ils étaient comptés comme une approbation FDA, avec le bonus « société sans revenus » (×1,35) :
# « Refined Energy Receives Provincial Approval for Golden Goose Drone Magnetic Survey » notait 0,74.
_PERMIT_RES = [
    re.compile(
        r"\b(?:receives?|obtains?|secures?|granted|wins?) (?:\w+ ){0,3}(?:ministerial|government|provincial|federal|"
        r"environmental|state|municipal) (?:approval|authori[sz]ation|clearance)"
    ),
    re.compile(
        r"\b(?:permits? (?:granted|issued|received|approved|renewed)|receives? (?:\w+ ){0,3}permits?\b|permit renewal|"
        r"environmental (?:approval|assessment certificate)|"
        r"(?:mining|exploration|operating|drilling|work|water use|land use) (?:permit|licen[cs]e|lease)s? "
        r"(?:has been |was )?(?:granted|approved|issued|received|renewed)|"
        r"obtient (?:\w+ ){0,3}permis|permis (?:octroye|delivre|obtenu|renouvele))"
    ),
]
# Contexte qui annule une « approbation » : elle n'a pas (encore) eu lieu, ou c'est un adjectif descriptif.
_APPROVAL_NEGATIVE_BEFORE = re.compile(
    r"(?:subject to|pending|upon|seek\w*|expected|expects?|anticipat\w*|potential|toward|towards|prior to|"
    r"submit\w*|filed for|file for|plans? to|if approved|in order to|sous reserve|en vue|en attente)\W+(?:\w+\W+){0,4}$"
)
_APPROVAL_NEGATIVE_INSIDE = re.compile(r"pathway|path to|agreement|meeting|designation|protocol|submission|application|filing|accept")
_ANNOUNCEMENT_HINT = re.compile(
    r"\b(?:today|announc\w*|has received|has been granted|has granted|received|aujourd'hui|annonce\w*|a recu|a obtenu)\b"
)


def _find_approval(scope: str, require_announcement: bool) -> tuple[EventType, str] | None:
    """Approbation de produit (REGULATORY_APPROVAL) d'abord, puis permis administratif (PERMIT)."""
    sentences = re.split(r"(?<=[.;!?])\s+", scope) if require_announcement else [scope]
    for event_type, regexes in ((EventType.REGULATORY_APPROVAL, _APPROVAL_RES), (EventType.PERMIT, _PERMIT_RES)):
        for sentence in sentences:
            if require_announcement and not _ANNOUNCEMENT_HINT.search(sentence):
                continue
            for regex in regexes:
                for m in regex.finditer(sentence):
                    before = sentence[max(0, m.start() - 60) : m.start()]
                    if _APPROVAL_NEGATIVE_BEFORE.search(before) or _APPROVAL_NEGATIVE_INSIDE.search(m.group(0)):
                        continue
                    return event_type, m.group(0)
    return None


_REGULATOR_MENTION_RE = re.compile(r"\b" + _REGULATOR + r"\b")

EVENT_PATTERNS: list[tuple[EventType, re.Pattern[str]]] = [
    (EventType.FINANCING, re.compile(
        r"\b(?:bought deal|private placement|public offering|prospectus offering|brokered (?:private )?placement|"
        r"non-brokered|flow-through|announces? (?:a )?(?:\$\S+ )?(?:equity )?financing|closes? (?:\S+ )?financing|"
        r"pricing of (?:\w+ ){0,3}offering|registered direct offering|placement prive|prise ferme|appel public|"
        r"financement (?:par|de|d'un))\b")),
    # Un TIERS (fonds activiste, actionnaire) écrit au conseil : c'est une opinion, pas une décision de la société.
    (EventType.ACTIVISM, re.compile(
        r"(?:\b(?:capital|partners|management|advisors|investors?|fund|llc|lp|stockholders?|shareholders?|group) "
        r"(?:\w+ ){0,2}(?:calls? (?:on|for|upon)|urges?|demands?|sends?|issues?|delivers?|releases?|files?) "
        r"(?:\w+ ){0,3}(?:letter|presentation|strategic review|sale|spin|board|changes?|proxy|nominees?|review)|"
        r"\bopen letter\b|\bletter to (?:the )?(?:board|shareholders|stockholders|ceo)\b|\bproxy (?:fight|contest|campaign)\b|"
        r"\bnominat\w* (?:\w+ ){0,3}(?:director (?:candidates|nominees)|nominees)\b|\bactivist\b|\bdissident\b|"
        r"\bi am writing (?:to you )?(?:as|on behalf of) (?:a |the )?(?:\w+ )?(?:stockholder|shareholder|holder)|"
        r"\blettre ouverte\b|\bactionnaire activiste\b)")),
    # Vote ou formalité sur un deal DÉJÀ annoncé : rien de neuf pour le prix.
    (EventType.SHAREHOLDER_VOTE, re.compile(
        r"\b(?:(?:stockholders?|shareholders?|unitholders?|securityholders?) (?:\w+ ){0,2}(?:approve|approves|approved|vote|votes|voted|"
        r"adopt|adopts|adopted|overwhelmingly)|(?:announces? )?(?:voting )?results of (?:\w+ ){0,3}meeting|voting results|"
        r"special meeting of (?:stockholders|shareholders)|(?:receives?|obtains?|secures?) (?:final )?(?:shareholder|stockholder) approval|"
        r"court approval (?:of|for) (?:the |its )?(?:plan of )?(?:arrangement|merger|transaction)|"
        r"final order|interim order|approbation des (?:actionnaires|porteurs)|actionnaires (?:approuvent|ont approuve)|"
        r"resultats? (?:du|des) vote)\b")),
    (EventType.TAKEOVER_TARGET, re.compile(
        r"\b(?:to be acquired by|agrees? to be acquired|agreement to be acquired|announces? (?:its )?sale to|"
        r"receives? (?:an? )?(?:unsolicited |non-binding |revised )?(?:acquisition )?(?:proposal|offer)|"
        r"takeover bid for|take-?private|going private|(?:sera|d'etre|etre) acquise? par|accepte d'etre acquise?|"
        r"recoit une (?:proposition|offre)|to be taken private)\b")),
    (EventType.MERGER, re.compile(
        r"\b(?:merger of equals|business combination|to merge with|merger agreement|plan of merger|"
        r"fusion|regroupement d'entreprises)\b")),
    (EventType.REGULATORY_MILESTONE, re.compile(
        r"\b(?:fast track|breakthrough (?:therapy|device) designation|orphan (?:drug )?designation|rare pediatric disease|"
        r"priority review|pdufa|accepts? (?:\w+ ){0,3}(?:nda|bla|maa|snda|sbla|filing|submission|application)|"
        r"(?:nda|bla|maa|ind|cta) (?:accepted|acceptance|clearance|cleared|submission|filing)|clears? (?:the |its )?ind|"
        r"end-of-phase|type [abc] meeting|special protocol assessment|approval pathway|regulatory pathway|"
        r"agreement (?:with the \w+ )?on (?:the )?(?:\w+ ){0,3}(?:design|protocol|pathway)|complete response letter|"
        r"clinical hold|refusal to file|submits? (?:\w+ ){0,3}(?:nda|bla|maa|application)|designation (?:de )?medicament orphelin)\b")),
    # Résultats d'essai clinique (absents du filtre jusqu'au 26/11 : KYMR +30 % le 23/11 n'aurait jamais été vu).
    (EventType.CLINICAL_RESULT, re.compile(
        r"\b(?:top-?line (?:[\w-]+ ){0,3}(?:results?|data|readout)|"
        r"(?:met|meets|achieved|achieves|hits?|missed|misses|did not meet|fails? to meet|failed to meet) "
        r"(?:\w+ ){0,3}(?:co-)?primary (?:efficacy )?end ?points?|"
        r"primary (?:efficacy )?end ?points? (?:was |were )?(?:met|achieved|not met|missed)|"
        r"(?:positive|negative|mixed|interim|final|statistically significant) (?:[\w-]+ ){0,4}(?:results|data) "
        r"(?:from|of|in) (?:the |its )?(?:[\w-]+ ){0,6}(?:phase|trial|study)|"
        r"phase (?:1|2|3|i|ii|iii|1/2|2/3)[ab]? (?:[\w-]+ ){0,4}(?:results|data|readout)|"
        r"resultats? (?:preliminaires|positifs|principaux|de l'essai)|critere (?:d'evaluation )?principal)\b")),
    # Opérations sans effet économique direct (ou négatif : regroupement d'actions).
    (EventType.CORPORATE_ACTION, re.compile(
        r"\b(?:reverse (?:stock |share )?split|share consolidation|stock split|consolidation of (?:its )?(?:common )?shares|"
        r"changes? (?:its )?(?:corporate )?name|name change|(?:ticker|trading) symbol change|"
        r"to (?:participate|present|speak) (?:in|at)|investor conferences?|healthcare conferences?|fireside chat|"
        r"annual general meeting|notice of (?:annual|special) meeting|declares? (?:\w+ ){0,3}dividend|"
        # déclaration d'initié (« Peter Marrone Announces Acquisition Of Securities Of Sendero ») et rachat d'actions propres
        r"acquisition of (?:\w+ ){0,2}securities|early warning|acquisition of own shares|purchase of own shares|"
        r"regroupement (?:des |d')actions|changement de (?:nom|denomination)|participera|conferences? (?:d')?investisseurs)\b")),
    (EventType.ACQUISITION, re.compile(
        r"\b(?:to acquire|acquires?|acquisition of|completes? (?:the )?acquisition|agreement to acquire|"
        r"acquiert|acquerir|acquisition de|fait l'acquisition|conclut l'acquisition)\b")),
    (EventType.CONTRACT_WIN, re.compile(
        r"\b(?:contracts?|awarded|awards?|purchase orders?|orders? (?:valued|worth|totall?ing|for)|"
        r"selected (?:by|as|to)|supply agreement|contrats?|commandes?|octroi|s'est vu (?:octroyer|attribuer)|"
        r"remporte|decroche)\b")),
    (EventType.STRATEGIC_REVIEW, re.compile(
        r"\b(?:strategic (?:review|alternatives)|exploring (?:a )?(?:potential )?sale|examen strategique|"
        r"options strategiques|processus d'examen)\b")),
    (EventType.EARNINGS, re.compile(
        r"\b(?:(?:first|second|third|fourth) quarter|q[1-4] (?:20\d\d|fiscal|results)|annual results|"
        r"financial results|quarterly results|record (?:revenue|quarter|results|sales)|resultats (?:financiers|du|"
        r"trimestriels|annuels)|(?:premier|deuxieme|troisieme|quatrieme) trimestre)\b")),
]  # fmt: skip

# Ordre de priorité : les approbations strictes passent juste après les fusions, avant les étapes réglementaires.
_APPROVAL_SLOT = [e for e, _ in EVENT_PATTERNS].index(EventType.REGULATORY_MILESTONE)

_ACQUIRE_OBJECT_RE = re.compile(r"\b(?:to acquire|agrees? to acquire|will acquire|acquires|agreement to acquire)\s+(?P<target>[a-z0-9][a-z0-9&.\-]{2,40})")

# Avec une offre « $X par action » ou « to acquire all … shares of <émetteur> », l'émetteur est la cible.
_ACQUIRE_ALL_RE = re.compile(
    r"acquire all of the (?:issued and )?outstanding (?:common |class [ab] )?shares of\s+(?P<target>[^,(.]{2,80})"
)


def _classify_scope(scope: str, *, is_title: bool) -> tuple[EventType, list[str]] | None:
    for i, (event_type, pattern) in enumerate(EVENT_PATTERNS):
        if i == _APPROVAL_SLOT:
            found = _find_approval(scope, require_announcement=not is_title)
            if found:
                return found[0], [found[1]]
        m = pattern.search(scope)
        if m:
            return event_type, [m.group(0)]
    if is_title:
        m = _REGULATOR_MENTION_RE.search(scope)
        if m:  # le titre parle d'un régulateur sans annoncer d'approbation : c'est une étape, pas une approbation
            return EventType.REGULATORY_MILESTONE, [m.group(0)]
    return None


# Titre qui n'annonce qu'un changement de direction : sans cette règle, le classement retombait sur le corps du texte
# (« Greenfire Resources Announces Management Change » classé ACQUISITION à cause de l'offre déjà en cours).
_MANAGEMENT_TITLE_RE = re.compile(
    r"\b(?:appoints?|appointment|names|named|hires|promotes|welcomes|elects?|nomme|nomination)\b[^.]{0,80}?"
    r"\b(?:ceo|cfo|coo|cto|chief|president|directors?|chair\w*|vice[- ]president|vp|officer|board|treasurer|"
    r"secretary|pdg|chef|administrat\w*|presidente?)\b|"
    r"\bmanagement (?:changes?|updates?|transition)\b|\b(?:resigns?|resignation|steps? down|departure|demission\w*)\b"
)


def classify_event(title_folded: str, lead_folded: str) -> tuple[EventType, list[str]]:
    found = _classify_scope(title_folded, is_title=True)
    if found:
        return found
    m = _MANAGEMENT_TITLE_RE.search(title_folded)
    if m:
        return EventType.CORPORATE_ACTION, [m.group(0)]
    found = _classify_scope(lead_folded, is_title=False)
    if found:
        return found
    return EventType.OTHER, []


def detect_firmness(
    lead_folded: str, primary: MoneyMention | None, mentions: list[MoneyMention], original_text: str
) -> tuple[Firmness, list[str]]:
    hits: list[tuple[Firmness, str]] = []
    for firmness, pattern in FIRMNESS_PATTERNS.items():
        m = pattern.search(lead_folded)
        if m:
            hits.append((firmness, m.group(0)))
    if primary is not None:
        # « up to » devant N'IMPORTE QUELLE mention du même montant (titre ou corps)
        same_amount = [mm for mm in mentions if abs(mm.value - primary.value) <= 0.01 * primary.value]
        for mm in same_amount:
            before = fold(original_text[max(0, mm.start - 30) : mm.start])
            if _UP_TO_RE.search(before):
                hits.append((Firmness.FRAMEWORK_OR_UP_TO, before.strip()[-20:]))
                break
    if not hits:
        return Firmness.UNKNOWN, []
    order = [Firmness.RUMOR, Firmness.LOI_MOU, Firmness.PREFERRED_BIDDER, Firmness.FRAMEWORK_OR_UP_TO, Firmness.DEFINITIVE]
    found = {f for f, _ in hits}
    for firmness in order:  # le plus prudent l'emporte
        if firmness in found:
            return firmness, [h for _, h in hits]
    return Firmness.UNKNOWN, [h for _, h in hits]


# ---------------------------------------------------------------------------
# Résultat
# ---------------------------------------------------------------------------


@dataclass
class DeterministicParse:
    issuer_listings: list[Listing] = field(default_factory=list)
    other_listings: list[Listing] = field(default_factory=list)
    issuer_pos: int | None = None
    company: str | None = None
    money: list[MoneyMention] = field(default_factory=list)
    primary_money: MoneyMention | None = None
    offer_price: MoneyMention | None = None
    doc_currency: str | None = None
    duration_months: float | None = None
    duration_flags: list[str] = field(default_factory=list)
    firmness: Firmness = Firmness.UNKNOWN
    firmness_hits: list[str] = field(default_factory=list)
    dilution: bool = False
    dilution_hits: list[str] = field(default_factory=list)
    event_type: EventType = EventType.OTHER
    event_hits: list[str] = field(default_factory=list)
    # Rachat : contrepartie en espèces (True), en actions (False) ou inconnue/mixte (None) ; date de clôture visée
    offer_cash: bool | None = None
    expected_close_months: float | None = None
    expected_close_text: str | None = None

    def default_currency(self, listing: Listing | None) -> str | None:
        if self.doc_currency:
            return self.doc_currency
        if listing is None:
            return None
        return "CAD" if listing.is_canadian else "USD"


LEAD_CHARS = 2500
FIRMNESS_EXTENDED_CHARS = 8000
# Événements pour lesquels un prix « par action » est un prix offert aux actionnaires
OFFER_EVENTS = (EventType.TAKEOVER_TARGET, EventType.MERGER, EventType.SHAREHOLDER_VOTE)

# ---------------------------------------------------------------------------
# Arbitrage de fusion : contrepartie en espèces ou en actions, date de clôture prévue
# ---------------------------------------------------------------------------
# Un écart vers un prix offert EN ESPÈCES se capte en achetant la cible ; une offre EN ACTIONS demanderait aussi de vendre
# à découvert l'acheteur (hors de portée d'un particulier) : seule la première peut être « sûre ».
_CASH_DEAL_RE = re.compile(
    r"\b(?:all[- ]cash|in cash|cash (?:consideration|offer|tender offer|transaction|deal|merger|purchase price)|"
    r"per (?:common )?share in cash|for cash|en especes|au comptant|en argent comptant)\b"
)
_STOCK_DEAL_RE = re.compile(
    r"\b(?:exchange ratio|stock[- ]for[- ]stock|all[- ]stock|in (?:common )?stock|share exchange|"
    r"(?:shares?|units?) of (?:\w+ ){1,4}(?:common )?(?:stock|shares) for each|ratio d'echange|en actions de)\b"
)
_QUARTER_END = {"first": 3, "1st": 3, "q1": 3, "second": 6, "2nd": 6, "q2": 6, "third": 9, "3rd": 9, "q3": 9, "fourth": 12, "4th": 12, "q4": 12,
                "premier": 3, "deuxieme": 6, "troisieme": 9, "quatrieme": 12}  # fmt: skip
_MONTHS = {m: i for i, m in enumerate(
    "january february march april may june july august september october november december".split(), start=1)}
_CLOSE_RE = re.compile(
    r"(?:expected to (?:close|be completed|complete|be consummated|be finalized)|anticipated to close|expects? (?:the transaction )?to close|"
    r"devrait (?:etre )?(?:conclue?|realisee?|cloturee?|finalisee?)|cloture (?:est )?prevue)"
    r"[^.;]{0,40}?\b(?P<when>"
    r"(?P<q>first|second|third|fourth|1st|2nd|3rd|4th|premier|deuxieme|troisieme|quatrieme) (?:calendar |fiscal )?(?:quarter|trimestre)(?: of| de)?(?: calendar| fiscal)? (?P<yq>20\d\d)|"
    r"(?P<qq>q[1-4]) (?P<yqq>20\d\d)|"
    r"(?P<h>first|second|premier|deuxieme|1st|2nd) (?:half|semestre)(?: of| de)? (?P<yh>20\d\d)|"
    r"(?P<pos>early|mid|late|end of|the end of|year[- ]end)[- ]?(?P<yp>20\d\d)|"
    r"(?P<m>january|february|march|april|may|june|july|august|september|october|november|december)(?: of)? (?P<ym>20\d\d))"
)


def find_expected_close(folded_text: str, pub_year: int | None, pub_month: int | None) -> tuple[float | None, str | None]:
    """Mois restants jusqu'à la clôture annoncée (« expected to close in the first quarter of 2027 » -> fin mars 2027)."""
    m = _CLOSE_RE.search(folded_text)
    if not m or not pub_year or not pub_month:
        return None, None
    if m.group("q"):
        year, month = int(m.group("yq")), _QUARTER_END[m.group("q")]
    elif m.group("qq"):
        year, month = int(m.group("yqq")), _QUARTER_END[m.group("qq")]
    elif m.group("h"):
        year, month = int(m.group("yh")), 6 if m.group("h") in ("first", "premier", "1st") else 12
    elif m.group("pos"):
        year, month = int(m.group("yp")), {"early": 4, "mid": 7}.get(m.group("pos"), 12)
    else:
        year, month = int(m.group("ym")), _MONTHS[m.group("m")]
    months = (year - pub_year) * 12 + (month - pub_month)
    if not 0 <= months <= 36:
        return None, None
    return float(max(months, 1)), m.group("when")


def detect_offer_cash(folded_text: str) -> bool | None:
    cash, stock = bool(_CASH_DEAL_RE.search(folded_text)), bool(_STOCK_DEAL_RE.search(folded_text))
    if cash and not stock:
        return True
    if stock and not cash:
        return False
    return None  # mixte (espèces + actions) ou non précisé


def parse(news: NewsItem) -> DeterministicParse:
    text = news.text
    title_len = len(news.title)
    folded_title = fold(news.title)
    # Fermeté, dilution et type d'événement : uniquement sur le corps utile (sans « À propos » ni mentions légales)
    folded_lead = fold(strip_boilerplate(text)[:LEAD_CHARS])
    result = DeterministicParse()

    groups = find_listing_groups(text)
    if groups:
        result.issuer_listings = [li for li, _ in groups[0]]
        result.issuer_pos = groups[0][0][1]
        result.other_listings = [li for grp in groups[1:] for li, _ in grp]
    result.company = extract_company(text, result.issuer_pos)

    if DOC_USD_RE.search(text):
        result.doc_currency = "USD"
    elif DOC_CAD_RE.search(text):
        result.doc_currency = "CAD"

    result.money = find_money(text)
    score_mentions(result.money, len(text), title_len)
    result.primary_money = choose_primary(result.money)
    result.offer_price = choose_offer_price(result.money)
    if result.offer_price is not None and result.primary_money is result.offer_price:
        # un prix PAR ACTION n'est pas la valeur du deal
        result.primary_money = choose_primary([m for m in result.money if m is not result.offer_price])

    pub = news.t_published
    near = folded_lead
    if result.primary_money is not None:
        p = result.primary_money
        near = fold(text[max(0, p.start - 300) : p.end + 300]) + " " + folded_lead
    result.duration_months, result.duration_flags = find_duration(near, pub.year if pub else None, pub.month if pub else None)

    result.firmness, result.firmness_hits = detect_firmness(folded_lead, result.primary_money, result.money, text)
    if result.firmness == Firmness.UNKNOWN:
        # Les gros communiqués (INSM, 24/11) ouvrent sur des puces promotionnelles : « Under the terms of the merger
        # agreement » n'arrive qu'au 5 000e caractère. Le texte étendu peut seulement établir DEFINITIVE (si rien de plus
        # prudent n'y figure), jamais dégrader ce que dit le début du communiqué.
        extended = fold(strip_boilerplate(text)[:FIRMNESS_EXTENDED_CHARS])
        firmness, hits = detect_firmness(extended, result.primary_money, result.money, text)
        if firmness == Firmness.DEFINITIVE:
            result.firmness, result.firmness_hits = firmness, hits
    result.dilution_hits = sorted({m.group(0) for m in DILUTION_RE.finditer(folded_lead)})
    result.dilution = bool(result.dilution_hits)

    result.event_type, result.event_hits = classify_event(folded_title, folded_lead)
    # Correction de sens pour les fusions-acquisitions
    if result.event_type in (EventType.ACQUISITION, EventType.MERGER) and result.company:
        m = _ACQUIRE_ALL_RE.search(folded_lead)
        if m and fold(result.company).split()[0] in m.group("target"):
            result.event_type = EventType.TAKEOVER_TARGET
            result.event_hits.append(m.group(0)[:60])
    if result.event_type == EventType.ACQUISITION and result.offer_price is not None and "to be acquired" in folded_lead:
        result.event_type = EventType.TAKEOVER_TARGET
    # « Sanofi to Acquire Insmed » publié sur la fiche d'Insmed (NASDAQ: INSM) : l'émetteur suivi est la CIBLE.
    if result.event_type == EventType.ACQUISITION and result.offer_price is not None and result.issuer_listings:
        m = _ACQUIRE_OBJECT_RE.search(folded_title) or _ACQUIRE_OBJECT_RE.search(folded_lead)
        if m:
            target = m.group("target")
            symbol = result.issuer_listings[0].symbol.split(".")[0].lower()
            company_last = fold(result.company).split()[-1] if result.company else ""
            if (len(symbol) >= 3 and target.startswith(symbol)) or (len(company_last) >= 4 and target.startswith(company_last)):
                result.event_type = EventType.TAKEOVER_TARGET
                result.event_hits.append(m.group(0)[:60])
    if result.event_type in OFFER_EVENTS and result.offer_price is not None:
        deal_text = fold(strip_boilerplate(text)[:FIRMNESS_EXTENDED_CHARS])
        result.offer_cash = detect_offer_cash(deal_text)
        result.expected_close_months, result.expected_close_text = find_expected_close(
            deal_text, pub.year if pub else None, pub.month if pub else None
        )
    return result


def ticker_context(news: NewsItem, issuer_pos: int | None, radius: int = 400) -> str:
    """Titre + texte autour du ticker de l'émetteur : second avis pour la vérification du nom de société."""
    if issuer_pos is None:
        return news.title
    text = news.text
    return f"{news.title}\n{text[max(0, issuer_pos - radius) : issuer_pos + radius]}"


def rules_extraction(det: DeterministicParse, priority: list[str]) -> Extraction:
    """Construit une Extraction complète à partir des seules règles (mode « rules », 0 $)."""
    listing = choose_listing(det.issuer_listings, priority)
    primary = det.primary_money
    offer = det.offer_price if det.event_type in OFFER_EVENTS else None
    if det.event_type == EventType.TAKEOVER_TARGET and offer is None:
        offer = det.offer_price
    confidence = 0.4 + (0.2 if det.event_hits else 0) + (0.2 if listing else 0) + (0.1 if primary else 0)
    return Extraction(
        ticker=listing.symbol if listing else None,
        exchange=listing.exchange if listing else None,
        company=det.company,
        event_type=det.event_type,
        monetary_value=primary.value if primary else None,
        currency=primary.currency if primary else None,
        duration_months=det.duration_months,
        firmness=det.firmness,
        offer_price_per_share=offer.value if offer else None,
        offer_currency=offer.currency if offer else None,
        dilution_flag=det.dilution,
        evidence=primary.raw if primary else None,
        confidence=min(confidence, 0.9),
    )
