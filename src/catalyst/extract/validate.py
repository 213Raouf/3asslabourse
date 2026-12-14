"""Validateur : fusionne règles + LLM de façon CONSERVATRICE, et contrôle tout contre le texte source.

Principes :
- le ticker du communiqué (regex) fait foi ; celui du LLM n'est accepté que s'il figure dans le texte ;
- un montant LLM n'est accepté que s'il correspond à un montant réellement présent dans le texte ;
- en cas de désaccord sur la fermeté, la plus prudente l'emporte ;
- la dilution est un OU logique (un seul des deux suffit à lever le drapeau).
"""

from __future__ import annotations

import re

from rapidfuzz import fuzz

from catalyst.extract.deterministic import (
    OFFER_EVENTS,
    DeterministicParse,
    MoneyMention,
    canonical_exchange,
    choose_listing,
    find_money,
    yahoo_symbol,
)
from catalyst.models import Catalyst, EventType, Extraction, Firmness, Flag, Listing, MarketData, NewsItem
from catalyst.textutil import fold, normalize_company, normalize_ws

_CAUTION_ORDER = [
    Firmness.RUMOR,
    Firmness.LOI_MOU,
    Firmness.PREFERRED_BIDDER,
    Firmness.FRAMEWORK_OR_UP_TO,
    Firmness.DEFINITIVE,
]
_VALID_EXCHANGES = {"TSX", "TSXV", "CSE", "CBOE_CA", "NASDAQ", "NYSE", "NYSE_AMERICAN", "OTC"}
MONETARY_EVENTS = {
    EventType.CONTRACT_WIN, EventType.TAKEOVER_TARGET, EventType.MERGER, EventType.ACQUISITION, EventType.FINANCING,
}  # fmt: skip
_AMOUNT_FLAGS = {
    Flag.AMOUNT_UNGROUNDED, Flag.AMOUNT_FROM_RULES, Flag.CURRENCY_ASSUMED, Flag.DURATION_FROM_LLM,
    Flag.MULTI_YEAR_UNSPECIFIED, Flag.DURATION_UNKNOWN,
}  # fmt: skip


def _close(a: float, b: float, tol: float = 0.01) -> bool:
    return abs(a - b) <= tol * max(abs(a), abs(b), 1e-9)


def _grounded_mention(value: float, det: DeterministicParse, evidence: str | None, text: str) -> MoneyMention | None:
    for mm in det.money:
        if mm.is_amount and _close(mm.value, value):
            return mm
    if evidence:
        ev = normalize_ws(evidence)
        if ev and fold(ev) in fold(normalize_ws(text)):
            for mm in find_money(ev):
                if _close(mm.value, value):
                    return mm
    return None


def _number_in_text(value: float, text: str) -> bool:
    """Le prix par action proposé par le LLM figure-t-il dans le texte (ex. 25.5 -> « 25.50 » ou « 25,50 ») ?"""
    integer, _, decimals = f"{value:.4f}".rstrip("0").rstrip(".").partition(".")
    pattern = re.escape(integer) + (r"[.,]" + re.escape(decimals) + r"0*" if decimals else r"(?:[.,]0+)?")
    return re.search(r"(?<![\d.,])" + pattern + r"(?![\d])", text) is not None


def _symbol_key(symbol: str) -> str:
    return symbol.upper().replace("-", ".")


def build_catalyst(
    news: NewsItem,
    det: DeterministicParse,
    llm: Extraction | None,
    *,
    priority: list[str],
    llm_name: str | None = None,
    llm_attempted: bool = False,
    rules_confidence: float = 0.5,
) -> Catalyst:
    text = news.text
    cat = Catalyst(news_id=news.db_id)
    cat.extractor = f"rules+{llm_name}" if llm is not None and llm_name else "rules"
    if llm_attempted and llm is None:
        cat.add_flag(Flag.LLM_FAILED)

    # 1. Cotation -------------------------------------------------------------------------
    listing = choose_listing(det.issuer_listings, priority)
    if listing is not None:
        cat.listing = listing
        cat.other_listings = [li for li in det.issuer_listings if li.yahoo_symbol != listing.yahoo_symbol]
        if llm and llm.ticker and _symbol_key(llm.ticker) not in {_symbol_key(li.symbol) for li in det.issuer_listings}:
            cat.add_flag(Flag.TICKER_DISAGREE)
    elif llm and llm.ticker and llm.exchange:
        exch = llm.exchange if llm.exchange in _VALID_EXCHANGES else canonical_exchange(llm.exchange)
        in_text = re.search(r"(?<![A-Za-z0-9])" + re.escape(llm.ticker) + r"(?![A-Za-z0-9])", text)
        if exch and in_text:
            cat.listing = Listing(exchange=exch, symbol=llm.ticker, yahoo_symbol=yahoo_symbol(exch, llm.ticker))
            cat.add_flag(Flag.TICKER_FROM_LLM)
    if cat.listing is None:
        cat.rejected, cat.reject_reason = True, "NO_TICKER"
        return cat
    if cat.listing.exchange == "OTC":
        cat.add_flag(Flag.OTC_LISTING)

    # 2. Société, type d'événement --------------------------------------------------------
    cat.company = det.company or (llm.company if llm else None)
    if llm is not None:
        cat.event_type = llm.event_type
        if det.event_type != EventType.OTHER and det.event_type != llm.event_type:
            cat.add_flag(Flag.EVENT_TYPE_DISAGREE)
    else:
        cat.event_type = det.event_type

    # 3. Montant (ancré dans le texte) ---------------------------------------------------
    mention: MoneyMention | None = None
    if llm is not None and llm.monetary_value:
        mention = _grounded_mention(llm.monetary_value, det, llm.evidence, text)
        if mention is None:
            if det.primary_money is not None:
                mention = det.primary_money
                cat.add_flag(Flag.AMOUNT_FROM_RULES)
            else:
                cat.add_flag(Flag.AMOUNT_UNGROUNDED)
    elif det.primary_money is not None:
        mention = det.primary_money
        if llm is not None:  # le LLM ne voit pas de montant de transaction, les règles oui
            cat.add_flag(Flag.AMOUNT_FROM_RULES)
    if mention is not None:
        cat.monetary_value = mention.value
        if mention.currency:
            cat.currency = mention.currency
        else:
            cat.currency = det.default_currency(cat.listing)
            if not det.doc_currency:
                cat.currency_assumed = True
                cat.add_flag(Flag.CURRENCY_ASSUMED)

    # 4. Durée ----------------------------------------------------------------------------
    if det.duration_months:
        cat.duration_months = det.duration_months
    elif llm is not None and llm.duration_months:
        cat.duration_months = llm.duration_months
        cat.add_flag(Flag.DURATION_FROM_LLM)
    elif cat.event_type == EventType.CONTRACT_WIN:
        cat.add_flag(Flag.DURATION_UNKNOWN)
    for flag in det.duration_flags:
        cat.add_flag(flag)

    # 5. Fermeté (la plus prudente l'emporte) --------------------------------------------
    known = [f for f in (det.firmness, llm.firmness if llm else Firmness.UNKNOWN) if f != Firmness.UNKNOWN]
    if known:
        cat.firmness = min(known, key=_CAUTION_ORDER.index)
        if len(set(known)) > 1:
            cat.add_flag(Flag.FIRMNESS_DISAGREE)
    else:
        cat.firmness = Firmness.UNKNOWN

    # 6. Dilution --------------------------------------------------------------------------
    cat.dilution_flag = det.dilution or bool(llm and llm.dilution_flag)
    if cat.dilution_flag:
        cat.add_flag(Flag.DILUTION)

    # 7. Prix offert par action (M&A) -------------------------------------------------------
    if cat.event_type in OFFER_EVENTS:
        if det.offer_price is not None:
            cat.offer_price_per_share = det.offer_price.value
            cat.offer_currency = det.offer_price.currency or det.default_currency(cat.listing)
            cat.offer_cash = det.offer_cash
            cat.expected_close_months, cat.expected_close_text = det.expected_close_months, det.expected_close_text
        elif llm is not None and llm.offer_price_per_share:
            if _number_in_text(llm.offer_price_per_share, text):
                cat.offer_price_per_share = llm.offer_price_per_share
                cat.offer_currency = llm.offer_currency or det.default_currency(cat.listing)
            else:
                cat.add_flag(Flag.OFFER_PRICE_UNGROUNDED)

    # 8. Montant et durée n'ont de sens que pour les événements chiffrables ----------------------
    # (sinon on affiche « 1,6 G$ » cité dans une lettre d'activiste, ou les actifs gérés par le fonds acheteur)
    if cat.event_type not in MONETARY_EVENTS:
        cat.monetary_value = cat.value_usd = cat.currency = None
        cat.duration_months = None
        cat.flags = [f for f in cat.flags if f not in _AMOUNT_FLAGS]

    cat.counterparty = llm.counterparty if llm else None
    cat.confidence = llm.confidence if llm is not None else rules_confidence
    return cat


def check_against_market(cat: Catalyst, md: MarketData, min_name_score: float = 70.0, context: str | None = None) -> None:
    """Deuxième contrôle, après récupération des données de marché : le ticker est-il le bon ?"""
    if md.last_price is None and not md.daily:
        cat.rejected, cat.reject_reason = True, "TICKER_NOT_FOUND"
        return
    check_name(cat, md.long_name or md.short_name, min_name_score, context=context)


# Mots trop courants pour prouver qu'un nom de société figure dans un texte (« Gold », « Resources », « First »...).
_GENERIC_NAME_WORDS = frozenset(
    "and of de du des et the gold silver copper nickel zinc lithium uranium mining mines minerals metals resources resource "
    "exploration explorations ventures energy power oil gas petroleum technologies technology tech therapeutics "
    "pharmaceuticals pharma biosciences bio sciences health medical capital financial global international industries "
    "systems solutions first new north south east west american canadian canada united royal national partners trust "
    "fund bank bancorp acquisition acquisitions".split()
)


def _acronym(normalized: str) -> str:
    return "".join(word[0] for word in normalized.split() if word not in {"and", "of", "de", "et"})


def name_in_text(market_name: str, context: str) -> bool:
    """Le premier mot distinctif du nom de la fiche boursière figure-t-il dans le texte (titre, abords du ticker) ?"""
    tokens = [t for t in normalize_company(market_name).split() if len(t) >= 3 and t not in _GENERIC_NAME_WORDS]
    if not tokens:
        return False
    return re.search(r"(?<![a-z0-9])" + re.escape(tokens[0]) + r"(?![a-z0-9])", normalize_company(context)) is not None


def check_name(cat: Catalyst, market_name: str | None, min_name_score: float = 70.0, context: str | None = None) -> None:
    """Le nom de société du communiqué correspond-il à la fiche boursière du ticker ?

    `context` (titre + texte autour du ticker) sert de second avis : sur les 5 TICKER_UNCERTAIN du 24-26/11, les 5 étaient
    faux, car le « nom » extrait était une ligne de date (TheNewswire) ou une phrase du paragraphe « À propos ».
    """
    if not market_name or not normalize_company(market_name):
        cat.add_flag(Flag.NAME_UNCHECKED)
        return
    b = normalize_company(market_name)
    a = normalize_company(cat.company) if cat.company else ""
    if a and fuzz.token_set_ratio(a, b) >= min_name_score:
        return
    if a and len(a) >= 2 and a.replace(" ", "") == _acronym(b):  # « HII » = Huntington Ingalls Industries
        return
    if context and name_in_text(market_name, context):
        return
    if not a:
        cat.add_flag(Flag.NAME_UNCHECKED)
        return
    cat.add_flag(Flag.TICKER_UNCERTAIN)
