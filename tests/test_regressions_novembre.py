"""Non-régression sur les vrais cas des 24-26 novembre 2026 (diagnostic du 26/11).

Chaque test reprend la forme exacte d'un communiqué mal traité : nom de société lu dans une ligne de date, prix
unitaire pris pour un montant, permis noté comme une approbation FDA, résultats cliniques invisibles, etc.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from catalyst.config import KeywordConfig, load_config
from catalyst.extract.deterministic import (
    LEAD_CHARS,
    choose_primary,
    extract_company,
    find_listing_groups,
    find_money,
    parse,
    score_mentions,
)
from catalyst.extract.validate import build_catalyst, check_name
from catalyst.ingest.dedupe import Deduplicator, title_language
from catalyst.ingest.keywords import KeywordFilter
from catalyst.models import Catalyst, EventType, Firmness, Flag, Listing
from catalyst.quant.score import score_event
from catalyst.store.db import Database
from catalyst.textutil import title_hash
from conftest import NOW, PRIORITY, REPO, news


def _company(text: str) -> str | None:
    groups = find_listing_groups(text)
    return extract_company(text, groups[0][0][1] if groups else None)


# --------------------------------------------------------------------------- nom de société / TICKER_UNCERTAIN
@pytest.mark.parametrize(
    "text, expected",
    [
        ("Vancouver, British Columbia, November 25, 2026 – TheNewswire - Westward Gold Inc. (CSE: WG, OTCQB: WGLIF)", "Westward Gold Inc."),
        ("Vancouver, British Columbia – November 24, 2026 – TheNewswire - Sendero Resources Corp. (TSXV: SEND)", "Sendero Resources Corp."),
        # aucun nom avant le ticker : mieux vaut « inconnu » que « – TheNewswire - November 26, 2026 »
        ("VANCOUVER, BRITISH COLUMBIA – TheNewswire - November 26, 2026 (TSXV: PINN, OTCQB: PSGCF)", None),
        ("POTOMAC, MD / ACCESS Newswire / November 23, 2026 / IGC Pharma, Inc. (NYSE American: IGC)", "IGC Pharma, Inc."),
        # ticker hors parenthèses, dans le paragraphe « À propos » : ce qui précède est une phrase
        ("our time. Sanofi is listed on EURONEXT: SAN and NASDAQ: SNY", None),
        ("operations that span approximately 400 locations in more than 40 countries. NYSE: AMCR; ASX: AMC", None),
    ],
)
def test_company_name_from_datelines(text, expected):
    assert _company(text) == expected


def _cat(company: str | None) -> Catalyst:
    return Catalyst(company=company, listing=Listing(exchange="TSXV", symbol="PINN", yahoo_symbol="PINN.V"))


def test_name_check_uses_title_and_ticker_surroundings_before_flagging():
    title = "Pinnacle Further Defines High-Grade Mineralization at El Potrero with True Widths of 4.33 metres"
    cat = _cat(None)
    check_name(cat, "Pinnacle Silver and Gold Corp.", context=title)
    assert Flag.TICKER_UNCERTAIN not in cat.flags and Flag.NAME_UNCHECKED not in cat.flags

    cat = _cat("GridAI Power Corp.")  # changement de nom : la fiche Yahoo a encore l'ancien
    check_name(cat, "GridAI Technologies Corp.", context="GridAI Technologies Corp. Changes Name to GridAI Power Corp.")
    assert Flag.TICKER_UNCERTAIN not in cat.flags

    cat = _cat("HII")  # la société se nomme par son sigle
    check_name(cat, "Huntington Ingalls Industries, Inc.", context="HII Awarded Largest International Contract")
    assert Flag.TICKER_UNCERTAIN not in cat.flags


def test_name_check_still_flags_a_ticker_pointing_to_another_company():
    cat = _cat("Acier Boréal inc.")
    check_name(cat, "Totally Different Mining Corp.", context="Acier Boréal obtient un contrat de 602 M$")
    assert Flag.TICKER_UNCERTAIN in cat.flags
    # un mot générique commun (« Gold ») ne suffit pas à valider le nom
    cat = _cat("Westward Gold Inc.")
    check_name(cat, "Golden Rapture Mining Corp.", context="Westward Gold Drills 7.6 Metres of 1.97 g Au/t")
    assert Flag.TICKER_UNCERTAIN in cat.flags


# --------------------------------------------------------------------------- montants
def _primary(text: str):
    mentions = find_money(text)
    score_mentions(mentions, len(text), 0)
    return choose_primary(mentions)


@pytest.mark.parametrize(
    "text",
    [
        "1,999,999 non-flow through units (“NFT Units”) at a price of $0.15 per NFT Unit (the “Offering”).",
        "approximately 14,285,714 flow through units at a price of $0.105 per FT Unit.",
        "Deliveries into a fixed price, take-or-pay contract at US$7/MMbtu (equivalent to ~US$7.8/Mcf3)",
        "a multi-year uranium price spike toward US$200/lb.",
        "Based on GLPI’s closing share price of $37.81 on November 23, the current dividend yields",
        "Preferred stock, $1.00 par value, 471,934 shares authorized, none outstanding",
        "the par value of each Class A ordinary share will increase from US$0.04 to US$0.24.",
        # résumé Newsfile coupé à 500 caractères : « $1.8 » sans son « million »
        "for total consideration of $1.8...",
    ],
)
def test_unit_prices_and_truncated_amounts_are_never_the_deal_value(text):
    assert _primary(text) is None


def test_real_amounts_survive_next_to_unit_prices():
    text = "up to 10,000,000 units at a price of $0.15 per Unit, for aggregate gross proceeds of up to $1,500,000."
    assert _primary(text).value == 1_500_000
    assert find_money("the global market was valued at US$1.93 trillion in 2025")[0].value == pytest.approx(1.93e12)


# --------------------------------------------------------------------------- permis ≠ approbation de produit
@pytest.mark.parametrize(
    "title",
    [
        "Refined Energy Receives Provincial Approval for Golden Goose Drone Magnetic Survey",
        "Acceleware Ltd. Receives Saskatchewan Ministerial Approval for Edam Lloydminster Project",
        "Adyton Resources Announces Wapolu Mining Lease Granted, Completing Key Permitting Milestone",
        "Lincoln Gold Advances Bell Mountain with Permit Renewal and Water Well Development",
    ],
)
def test_administrative_permits_are_permit_not_product_approval(title):
    assert parse(news(title, "Company Corp. (TSXV: ABC) announces it.")).event_type == EventType.PERMIT


def test_fda_approval_stays_a_product_approval():
    item = news("Cogent Biosciences Announces FDA Approval and Launch of EKITNA™ (bezuclastinib)", "Cogent (Nasdaq: COGT) today announced.")
    assert parse(item).event_type == EventType.REGULATORY_APPROVAL


def test_permit_gets_no_pre_revenue_boost_and_stays_far_below_an_fda_approval(cfg):
    from catalyst.models import MarketFeatures

    feat = MarketFeatures(symbol="RUU.CN", provider="t", computed_at=NOW, market_cap_usd=5e6, revenue_ttm_usd=None)
    permit = Catalyst(event_type=EventType.PERMIT, listing=Listing(exchange="CSE", symbol="RUU", yahoo_symbol="RUU.CN"))
    approval = permit.model_copy(update={"event_type": EventType.REGULATORY_APPROVAL})
    th, m, p = cfg.thresholds, cfg.margins, cfg.settings.paper
    assert score_event(permit, feat, th, m, p).materiality == pytest.approx(0.20)
    assert score_event(approval, feat, th, m, p).materiality > 0.7


# --------------------------------------------------------------------------- résultats d'essais cliniques
@pytest.mark.parametrize(
    "title",
    [
        "Kymera Therapeutics Announces Positive Results from BROADEN2 Phase 2b Trial of KT-621 in Atopic Dermatitis",
        "Helus Pharma Announces Positive Topline Results from Phase 3 APPROACH Study evaluating HLP003",
        "Vir Biotechnology Announces Primary Endpoint Met in Pivotal Phase 3 ECLIPSE 1 Trial",
        "Edgewise Therapeutics' Sevasemten Misses Primary Endpoint in Pivotal GRAND CANYON Trial",
    ],
)
def test_clinical_readouts_are_classified(title):
    assert parse(news(title, "Biotech Inc. (Nasdaq: BIO) today announced.")).event_type == EventType.CLINICAL_RESULT


@pytest.mark.parametrize(
    "title, expected",
    [
        ("Amylyx Pharmaceuticals Reports Third Quarter 2026 Financial Results", EventType.EARNINGS),
        ("MAIA Biotechnology Begins Dosing Patients in Spain for Pivotal Phase 3 THIO-104 Clinical Trial", EventType.OTHER),
    ],
)
def test_not_every_trial_mention_is_a_clinical_result(title, expected):
    assert parse(news(title, "Biotech Inc. (Nasdaq: BIO) today announced.")).event_type == expected


def test_keyword_filter_lets_clinical_readouts_through():
    kf = KeywordFilter(load_config(REPO / "config").keywords)
    assert kf.match_item("Kymera Therapeutics Announces Positive Results from BROADEN2 Phase 2b Trial", "").passed
    assert kf.match_item("Sellas Announces Positive Topline Results from Pivotal REGAL Trial", "").passed


# --------------------------------------------------------------------------- filtre : même fenêtre pour tous les fils
def test_keyword_window_ignores_boilerplate_at_the_end_of_full_text_summaries():
    kf = KeywordFilter(KeywordConfig(triggers=["approval", "record"], summary_chars=600))
    summary = "Vancouver – TheNewswire - IDEX Metals Corp. (TSXV: IDEX) announces a non-brokered private placement. " + "x" * 700
    summary += " Closing is subject to the approval of the TSX Venture Exchange. Shareholders of record."
    assert not kf.match_item("IDEX Metals Announces Non-Brokered Private Placement of Units", summary).passed
    assert kf.match_item("Torex receives approval of its mine permit", summary).passed


# --------------------------------------------------------------------------- fermeté des fusions-acquisitions
def _insm_like(extra_before_terms: str = "") -> str:
    bullets = "Sanofi will gain access to two first-in-disease commercialized products and pipeline assets. " * 40
    return (
        f"BRIDGEWATER, N.J. /PRNewswire/ -- Sanofi today announced an agreement to acquire Insmed (Nasdaq: INSM). {bullets}"
        f"{extra_before_terms}Under the terms of the merger agreement, Sanofi will acquire all outstanding shares of "
        "Insmed for $175 per share in cash."
    )


def test_signed_merger_agreement_found_beyond_the_lead_is_definitive():
    body = _insm_like()
    assert body.index("Under the terms") > LEAD_CHARS
    det = parse(news("Sanofi to Acquire Insmed in Strategic Step that Strengthens Long-Term Future", body))
    assert det.firmness == Firmness.DEFINITIVE
    assert det.event_type == EventType.TAKEOVER_TARGET and det.offer_price.value == 175


def test_extended_text_never_upgrades_an_ambiguous_deal():
    body = _insm_like("The parties had previously signed a non-binding letter of intent. ")
    assert parse(news("Sanofi to Acquire Insmed", body)).firmness == Firmness.UNKNOWN


# --------------------------------------------------------------------------- titres « direction » et déclarations d'initiés
@pytest.mark.parametrize(
    "title, body",
    [
        ("Greenfire Resources Announces Management Change",
         "Greenfire Resources Ltd. (TSX: GFR) announces the departure of its VP Finance, ahead of the acquisition of the company."),
        ("PlasCred Appoints Alan Withey as Chief Financial Officer",
         "PlasCred Circular Innovations Inc. (CSE: PLAS) announces it has signed a services contract with its new CFO."),
        ("Peter Marrone Announces Acquisition Of Securities Of Sendero Resources Corp.",
         "Peter Marrone announces that he acquired 1,415,094 units of Sendero Resources Corp. (TSXV: SEND)."),
    ],
)  # fmt: skip
def test_management_and_insider_titles_are_not_deals(title, body):
    assert parse(news(title, body)).event_type == EventType.CORPORATE_ACTION


def test_title_with_appointment_and_acquisition_keeps_the_acquisition():
    title = "Viomi Technology Appoints Zhigang (Sam) Yang as Chief Financial Officer and Enters into Agreement to Acquire Bi"
    assert parse(news(title, "Viomi Technology Co., Ltd (NASDAQ: VIOT) today announced.")).event_type == EventType.ACQUISITION


# --------------------------------------------------------------------------- doublons FR / EN
def test_title_language():
    assert title_language("CHARBONE présente les résultats financiers du T3 2026, marqués par une croissance") == "fr"
    assert title_language("Charbone Reports Q3 2026 Financial Results with Gas Income and Margin Growth") == "en"
    assert title_language("Q3 2026") is None


def test_french_and_english_versions_of_one_release_are_merged():
    db = Database(":memory:")
    dd = Deduplicator(db)
    listing = Listing(exchange="TSXV", symbol="CH", yahoo_symbol="CH.V")
    en = news("Charbone Reports Q3 2026 Financial Results with Gas Income and Margin Growth", source="thenewswire", external_id="en")
    en.db_id = db.insert_news(en, title_hash(en.title), "SCORED")
    db.insert_catalyst(en.db_id, Catalyst(listing=listing), None, NOW)

    fr = news("CHARBONE présente les résultats financiers du T3 2026, marqués par une croissance", source="thenewswire", external_id="fr")
    fr.db_id = db.insert_news(fr, title_hash(fr.title), "NEW")
    assert dd.find_translation(fr, "CH.V") == en.db_id
    # autre société, ou même langue, ou trop loin dans le temps : pas un doublon
    assert dd.find_translation(fr, "SCD.V") is None
    en2 = news("Charbone Announces Closing of Its Private Placement and Grant of Options", source="thenewswire", external_id="en2")
    assert dd.find_translation(en2, "CH.V") is None
    late = news(fr.title, source="thenewswire", external_id="fr2", published=fr.t_published + timedelta(hours=3))
    assert dd.find_translation(late, "CH.V") is None


def test_pipeline_rules_end_to_end_keep_insm_takeover_terms():
    det = parse(news("Sanofi to Acquire Insmed", _insm_like()))
    cat = build_catalyst(news("Sanofi to Acquire Insmed", _insm_like()), det, None, priority=PRIORITY)
    assert cat.event_type == EventType.TAKEOVER_TARGET and cat.firmness == Firmness.DEFINITIVE
    assert cat.offer_price_per_share == 175
