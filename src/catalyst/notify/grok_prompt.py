"""Prompt contextualisé, prêt à coller dans Grok (web/app) pour l'étape 4 manuelle.

Il transmet les faits DÉJÀ vérifiés, et exige des sources, une contre-thèse et « rien trouvé » plutôt qu'une invention.
"""

from __future__ import annotations

from catalyst.models import Catalyst, EventType, MarketFeatures, NewsItem, ScoreResult
from catalyst.notify.format import EVENT_LABELS, FIRMNESS_LABELS, fmt_money, fmt_pct, fmt_time_et, source_label


def _facts(cat: Catalyst, feat: MarketFeatures, score: ScoreResult) -> list[str]:
    facts: list[str] = []
    comps = score.components
    if cat.monetary_value:
        value = fmt_money(cat.monetary_value, cat.currency)
        if cat.duration_months:
            value += f" sur {cat.duration_months:.0f} mois"
        facts.append(f"valeur annoncée {value}")
    facts.append(f"fermeté : {FIRMNESS_LABELS[cat.firmness]}")
    if comps.get("revenue_ratio") is not None:
        facts.append(f"valeur annuelle ≈ {fmt_pct(comps['revenue_ratio'], signed=False)} des revenus annuels")
    if comps.get("mcap_ratio") is not None:
        facts.append(f"≈ {fmt_pct(comps['mcap_ratio'], signed=False)} de la capitalisation")
    if comps.get("premium") is not None:
        facts.append(f"prime offerte ≈ {fmt_pct(comps['premium'])} vs le cours avant l'annonce")
    if feat.market_cap_usd:
        facts.append(f"capitalisation ≈ {fmt_money(feat.market_cap_usd, 'USD')}")
    if feat.move_pct is not None:
        facts.append(f"variation depuis la publication {fmt_pct(feat.move_pct)}")
    if cat.dilution_flag:
        facts.append("le communiqué mentionne un financement / une émission d'actions")
    return facts


def build_grok_prompt(news: NewsItem, cat: Catalyst, feat: MarketFeatures, score: ScoreResult) -> str:
    listing = cat.listing
    assert listing is not None
    company = cat.company or listing.symbol
    tag = listing.cashtag
    event = EVENT_LABELS[cat.event_type]
    if cat.event_type == EventType.CONTRACT_WIN and cat.counterparty:
        event += f" avec {cat.counterparty}"
    facts = "; ".join(_facts(cat, feat, score))
    return (
        f"Contexte : {company} ({tag}, {listing.exchange}) a publié le {fmt_time_et(news.t_published)} "
        f"via {source_label(news.source)} : « {news.title} ».\n"
        f"Événement détecté : {event}. Faits chiffrés déjà vérifiés : {facts}.\n\n"
        f"Analyse les publications sur X des dernières 48 h concernant {tag} et « {company} », puis réponds de façon structurée :\n"
        "1. Crédibilité : la nouvelle est-elle confirmée par la source primaire (communiqué officiel, dépôt SEDAR+ ou EDGAR) ? "
        "Y a-t-il un démenti, une correction ou des précisions ?\n"
        "2. Consensus : que disent les traders et analystes crédibles ? Cite les comptes et les liens. Distingue les comptes "
        "reconnus des comptes promotionnels, anonymes récents ou suspects d'être des bots. Combien de comptes distincts en parlent ?\n"
        "3. Contre-thèses et risques : dilution (financement, bought deal, placement privé, bons de souscription), dette, "
        "risque réglementaire ou d'exécution, conditions réelles (montant « jusqu'à », options, durée), historique de promotion du titre.\n"
        "4. Précédents : ce titre ou ses pairs ont-ils connu un mouvement comparable après une annonce similaire, et que "
        "s'est-il passé dans les jours suivants ?\n"
        "5. Fuite : la nouvelle circulait-elle sur X avant la publication officielle ?\n"
        "Règles : cite tes sources avec leurs liens. Si tu ne trouves rien de fiable sur un point, écris « rien trouvé » "
        "plutôt que de supposer. Ne donne aucune recommandation d'achat ou de vente."
    )
