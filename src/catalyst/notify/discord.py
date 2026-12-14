"""Alertes Discord (webhook).

Message 1 : verdict en une ligne + les 4 feux (capitalisation, halt, réaction, liquidité) + détails chiffrés.
Message 2 : prompt Grok (vérification sur X), facile à copier.
Message 3 : analyse IA (arrive ensuite, ~1-2 min) : signe, interprétation, gestion typique, pièges, sources.
Suivi     : quand une alerte reçue hors séance ou pendant un halt peut enfin être mesurée.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

import httpx

from catalyst.models import (
    FLAG_LABELS_FR,
    SEVERE_FLAGS,
    Catalyst,
    EventType,
    Firmness,
    Flag,
    HaltStatus,
    MarketFeatures,
    NewsItem,
    PricedIn,
    ScoreResult,
    Tier,
)
from catalyst.notify.format import (
    EVENT_LABELS,
    FIRMNESS_LABELS,
    PRICED_IN_LABELS,
    PROFILE_LABELS,
    cap_bucket,
    certitude_label,
    fmt_duration,
    fmt_money,
    fmt_pct,
    fmt_price,
    fmt_time_et,
    fr_number,
    halt_code_label,
    source_label,
)
from catalyst.notify.grok_prompt import build_grok_prompt

if TYPE_CHECKING:
    from catalyst.analyst.agents import WorkflowResult

log = logging.getLogger(__name__)

_COLORS = {Tier.A: 0x2ECC71, Tier.B: 0xF39C12, Tier.C: 0x95A5A6}
VERDICTS = {Tier.A: "🟢 À REGARDER MAINTENANT", Tier.B: "🟠 À SURVEILLER", Tier.C: "⚪ IGNORER"}
AI_VERDICTS = {"A_REGARDER_MAINTENANT": "🟢 à regarder maintenant", "A_SURVEILLER": "🟠 à surveiller", "IGNORER": "⚪ à ignorer"}
EMBED_TOTAL_LIMIT = 6000  # limite Discord : titre + description + champs + pied de page
# Drapeaux déjà exprimés par les 4 feux : inutile de les répéter dans « Qualité des données »
_SHOWN_ELSEWHERE = {Flag.OUTSIDE_SESSION, Flag.EXTENDED_HOURS, Flag.LARGE_CAP, Flag.PRE_REVENUE, Flag.LIQUIDITY_LOW}


_FIRMNESS_EVENTS = {EventType.CONTRACT_WIN, EventType.TAKEOVER_TARGET, EventType.MERGER, EventType.ACQUISITION}


def display_name(cat: Catalyst, feat: MarketFeatures | None = None) -> str:
    """Nom officiel (fiche boursière) en priorité : le nom extrait du communiqué peut contenir du bruit."""
    if feat is not None and feat.long_name:
        return feat.long_name
    return cat.company or (cat.listing.symbol if cat.listing else "?")


def _trim(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _field(name: str, lines: list[str], inline: bool = False) -> dict:
    value = "\n".join(line for line in lines if line) or "n/d"
    return {"name": _trim(name, 256), "value": _trim(value, 1024), "inline": inline}


def _embed_size(embed: dict) -> int:
    size = len(embed.get("title", "")) + len(embed.get("description", "")) + len(embed.get("footer", {}).get("text", ""))
    return size + sum(len(f["name"]) + len(f["value"]) for f in embed.get("fields", []))


def _fit_embed(embed: dict, limit: int = EMBED_TOTAL_LIMIT) -> dict:
    """Raccourcit les champs les plus longs jusqu'à respecter la limite totale de Discord."""
    while _embed_size(embed) > limit and embed.get("fields"):
        longest = max(embed["fields"], key=lambda f: len(f["value"]))
        excess = _embed_size(embed) - limit
        new_len = max(40, len(longest["value"]) - excess - 1)
        if new_len >= len(longest["value"]):
            embed["fields"].remove(longest)
            continue
        longest["value"] = _trim(longest["value"], new_len)
    return embed


# --------------------------------------------------------------------------- les 4 feux
def _halt_light(feat: MarketFeatures) -> str:
    halt = feat.halt
    if halt.status == HaltStatus.HALTED:
        since = f" depuis {fmt_time_et(halt.since)}" if halt.since else ""
        code = f" ({halt_code_label(halt.reason)})" if halt.reason else ""
        return f"🟢 **Halt EN COURS**{code}{since} — la bourse a gelé le titre le temps que la nouvelle soit diffusée"
    if halt.status == HaltStatus.NOT_HALTED:
        return "⚪ Pas de halt"
    return "❔ Halt : statut inconnu (aucune source pour ce marché)"


def _reaction_light(feat: MarketFeatures, score: ScoreResult) -> str:
    if feat.halt.status == HaltStatus.HALTED:
        return "⚪ Réaction : prix figé pendant le halt (normal) — c'est la réouverture qui la montrera"
    parts = []
    if feat.move_pct is not None:
        atr = f" = {feat.move_atr:+.1f} ATR".replace(".", ",") if feat.move_atr is not None else ""
        parts.append(f"Δ depuis la publication {fmt_pct(feat.move_pct)}{atr}")
    if feat.rvol is not None:
        where = " (pré/post-marché)" if (feat.rvol_method or "").startswith("EXT") else ""
        parts.append(f"volume ×{fr_number(feat.rvol, 1)} la normale{where}")
    detail = " · ".join(parts) or "non mesurable"
    if feat.session_state != "OPEN" and feat.rvol is None:
        ext = " (prix pré/post-marché, peu de volume)" if Flag.EXTENDED_HOURS in feat.flags else ""
        return f"⚪ Réaction : marché fermé, pas encore jugée — {detail}{ext}"
    if Flag.MARKET_DISAGREES in score.flags:
        return f"🔴 Réaction : le titre baisse malgré la nouvelle — {detail}"
    if score.priced_in == PricedIn.PRICED_IN:
        return f"🔴 Réaction : déjà faite, le mouvement est derrière — {detail}"
    if score.activity_confirmed:
        return f"🟢 Réaction confirmée — {detail}"
    if feat.rvol is not None and feat.rvol < 1.0:
        return f"🔴 Réaction : le marché ne s'y intéresse pas — {detail}"
    return f"🟡 Réaction modérée — {detail}"


def _liquidity_light(feat: MarketFeatures, score: ScoreResult) -> str:
    adv = f"{fmt_money(feat.adv20_usd, 'USD')}/jour échangés en moyenne"
    if score.liquidity_ok is True:
        return f"🟢 Liquidité : {adv}"
    if score.liquidity_ok is False:
        return f"🔴 Liquidité trop faible : {adv} (difficile d'entrer et sortir sans bouger le prix)"
    return "❔ Liquidité inconnue"


def four_lights(feat: MarketFeatures, score: ScoreResult) -> list[str]:
    dot, reading = cap_bucket(feat.market_cap_usd)
    cap = f"{dot} Capitalisation {fmt_money(feat.market_cap_usd, 'USD')} — {reading}"
    if Flag.PRE_REVENUE in score.flags:
        cap += " · société sans revenus significatifs"
    return [cap, _halt_light(feat), _reaction_light(feat, score), _liquidity_light(feat, score)]


def profile_line(score: ScoreResult) -> str:
    """« 🎯 SÛR · certitude élevée · potentiel +3,1 % · si échec −12 % » : les deux axes en une ligne."""
    if not score.profile:
        return ""
    parts = [f"{PROFILE_LABELS.get(score.profile, score.profile)} · certitude {certitude_label(score.certitude)}"]
    if score.potential_pct is not None:
        parts.append(f"potentiel {fmt_pct(score.potential_pct)}")
    if score.annualized_pct is not None:
        parts.append(f"≈ {fmt_pct(score.annualized_pct, signed=False)} par an")
    if score.downside_pct is not None:
        parts.append(f"si échec {fmt_pct(score.downside_pct)}")
    line = " · ".join(parts)
    if score.certitude_reason:
        line += f"\n_{score.certitude_reason}_"
    return line


def verdict_reason(feat: MarketFeatures, score: ScoreResult) -> str:
    if score.tier == Tier.A and score.playbook == "ARBITRAGE":
        return (
            f"Rachat signé : gain plafonné à {fmt_pct(score.potential_pct)} si le deal se conclut (probable, pas garanti). "
            "C'est le risque d'échec qui paie cet écart."
        )
    if score.tier == Tier.A:
        if feat.halt.status == HaltStatus.HALTED:
            trigger = f"halt {feat.halt.reason or ''} en cours".replace("  ", " ")
        else:
            trigger = f"volume ×{fr_number(feat.rvol or 0, 1)} la normale"
        return f"Nouvelle majeure pour la taille de la société, réaction confirmée ({trigger}), pas encore intégrée."
    return (score.reasons[0][0].upper() + score.reasons[0][1:] + ".") if score.reasons else ""


# --------------------------------------------------------------------------- message principal
def build_alert_messages(
    news: NewsItem,
    cat: Catalyst,
    feat: MarketFeatures,
    score: ScoreResult,
    *,
    latency_seconds: float | None,
    score_id: int | None = None,
    followup_of: tuple[Tier, float | None] | None = None,
    analyst_pending: bool = False,
) -> list[dict]:
    listing = cat.listing
    assert listing is not None
    comps = score.components
    cur = feat.quote_currency or ""

    catalyst_lines = [f"**{EVENT_LABELS[cat.event_type]}**"]
    if cat.monetary_value:
        value = fmt_money(cat.monetary_value, cat.currency)
        if cat.currency and cat.currency != "USD" and cat.value_usd:
            value += f" (≈ {fmt_money(cat.value_usd, 'USD')})"
        catalyst_lines.append(f"Valeur : {value}")
    if cat.duration_months:
        annual = comps.get("annual_value_usd")
        extra = f" → {fmt_money(annual, 'USD')}/an" if annual else ""
        catalyst_lines.append(f"Durée : {cat.duration_months:.0f} mois{extra}")
    if cat.event_type in _FIRMNESS_EVENTS or cat.firmness != Firmness.UNKNOWN:
        catalyst_lines.append(f"Fermeté : {FIRMNESS_LABELS[cat.firmness]}")
    if cat.offer_price_per_share:
        catalyst_lines.append(f"Prix offert : {fmt_price(cat.offer_price_per_share)} {cat.offer_currency or ''}/action")
    if cat.counterparty:
        catalyst_lines.append(f"Contrepartie : {cat.counterparty}")

    materiality_lines = []
    if comps.get("revenue_ratio") is not None:
        materiality_lines.append(f"Valeur/an ÷ revenus TTM : {fmt_pct(comps['revenue_ratio'], signed=False)}")
    if comps.get("mcap_ratio") is not None:
        materiality_lines.append(f"Valeur ÷ capitalisation : {fmt_pct(comps['mcap_ratio'], signed=False)}")
    if comps.get("earnings_impact") is not None:
        materiality_lines.append(
            f"Impact bénéfice implicite ÷ cap. : {fmt_pct(comps['earnings_impact'], signed=False)} "
            f"(marge supposée {fmt_pct(comps.get('margin_assumed'), signed=False)})"
        )
    if comps.get("premium") is not None:
        materiality_lines.append(f"Prime vs cours pré-annonce : {fmt_pct(comps['premium'])}")
    if comps.get("spread_remaining") is not None:
        materiality_lines.append(f"**Reste à gagner jusqu'au prix d'offre : {fmt_pct(comps['spread_remaining'])}**")
    if cat.offer_cash is not None:
        materiality_lines.append("Contrepartie : " + ("en espèces" if cat.offer_cash else "en actions de l'acheteur"))
    if cat.expected_close_text:
        materiality_lines.append(f"Clôture prévue : {cat.expected_close_text}")
    if comps.get("mcap_factor") is not None:
        materiality_lines.append(f"Coefficient taille de la société : ×{fr_number(comps['mcap_factor'], 2)}")
    if comps.get("pre_revenue_boost") is not None:
        materiality_lines.append(f"Bonus société sans revenus : ×{fr_number(comps['pre_revenue_boost'], 2)}")
    materiality_lines.append(f"Score matérialité : {fr_number(score.materiality, 2)} (A ≥ 0,60)")

    delay = f" (retard ~{feat.delay_minutes} min)" if feat.delay_minutes else ""
    ext = " pré/post-marché" if Flag.EXTENDED_HOURS in feat.flags else ""
    market_lines = [
        f"Dernier{ext} : {fmt_price(feat.last_price)} {cur}{delay}",
        f"Réf. avant publication : {fmt_price(feat.ref_price)} ({feat.ref_method or 'n/d'})",
        f"Déjà intégré ? {PRICED_IN_LABELS[score.priced_in]}",
    ]

    risk_lines = []
    if score.risk:
        risk = score.risk
        risk_lines.append(
            f"Stop {fmt_price(risk.stop)} {cur} (entrée {fmt_price(risk.entry)} − 1,5 × ATR {fmt_price(feat.atr)})"
        )
        risk_lines.append(
            f"Taille max {risk.max_shares} actions → perte au stop ≈ "
            f"{fmt_money(risk.max_shares * risk.risk_per_share * (feat.fx_to_usd or 1), 'USD')}"
        )
    if score.max_position_usd:
        risk_lines.append(f"Plafond liquidité (1 % du volume quotidien) : {fmt_money(score.max_position_usd, 'USD')}")
    if feat.halt.status == HaltStatus.HALTED or Flag.EXTENDED_HOURS in feat.flags:
        risk_lines.append("⚠ L'entrée réelle sera le prix de réouverture / d'ouverture, pas ce prix-ci.")

    quality = [
        ("⛔ " if f in SEVERE_FLAGS else "⚠ ") + FLAG_LABELS_FR.get(f, f) for f in score.flags if f not in _SHOWN_ELSEWHERE
    ]

    arbitrage_lines: list[str] = []
    if score.playbook == "ARBITRAGE":
        annual = f" (≈ {fmt_pct(score.annualized_pct, signed=False)} par an)" if score.annualized_pct is not None else ""
        if score.downside_pct is not None:
            downside = (
                f"Perte si le deal échoue : {fmt_pct(score.downside_pct)} (retour au cours d'avant l'annonce ; davantage si le "
                "titre avait déjà monté sur des rumeurs)"
            )
        else:
            downside = "Perte si le deal échoue : inconnue ici (annonce antérieure) — retrouver le cours d'avant l'annonce"
        arbitrage_lines = [
            f"Gain si le deal se conclut : {fmt_pct(score.potential_pct)}{annual}",
            downside,
            "À vérifier : autorisations restantes (antitrust, actionnaires, tribunal), date limite de l'accord, financement.",
        ]

    fields = [
        _field("Les 4 feux (à lire dans l'ordre)", four_lights(feat, score)),
        _field("Catalyseur", catalyst_lines, inline=True),
        _field("Taille de la nouvelle", materiality_lines, inline=True),
        _field("Prix", market_lines),
    ]
    if arbitrage_lines:
        fields.insert(1, _field("Arbitrage de fusion (gain plafonné, risque d'échec)", arbitrage_lines))
    if risk_lines:
        fields.append(_field("Plan paper trading", risk_lines))
    if score.reasons and score.tier != Tier.A:
        fields.append(_field("Pourquoi pas niveau A", [f"• {r}" for r in score.reasons]))
    if quality:
        fields.append(_field("Qualité des données", quality))

    if followup_of is not None:
        old_tier, old_price = followup_of
        change = "" if old_tier == score.tier else f" (était {old_tier.value})"
        since_alert = ""
        if old_price and feat.last_price:
            since_alert = f" · {fmt_pct(feat.last_price / old_price - 1)} depuis l'alerte"
        header = (
            f"🔁 **SUIVI — {VERDICTS[score.tier]} · niveau {score.tier.value}{change} — {listing.yahoo_symbol} · "
            f"{display_name(cat, feat)}**\n"
            f"Le marché peut maintenant juger la nouvelle du {fmt_time_et(news.t_published)}{since_alert}"
        )
    else:
        profile = profile_line(score)
        header = (
            f"**{VERDICTS[score.tier]} — niveau {score.tier.value} — {listing.yahoo_symbol} · {display_name(cat, feat)}**\n"
            + (f"{profile}\n" if profile else "")
            + f"{verdict_reason(feat, score)}\n"
            f"Publié {fmt_time_et(news.t_published)} ({source_label(news.source)}) · alerte après {fmt_duration(latency_seconds)}"
        )
    footer = "Aide à la décision — pas un conseil financier" + (f" · score #{score_id}" if score_id is not None else "")
    if analyst_pending:
        footer = "Analyse IA dans un message séparé (1 à 3 min, plus si la limite de débit est atteinte) · " + footer
    embed = {
        "title": _trim(news.title, 256),
        "url": news.url or None,
        "color": _COLORS[score.tier],
        "fields": fields[:25],
        "footer": {"text": footer},
    }
    if not news.url:
        embed.pop("url")
    summary = {"content": _trim(header, 2000), "embeds": [_fit_embed(embed)], "allowed_mentions": {"parse": []}}
    if followup_of is not None:
        return [summary]

    prompt = build_grok_prompt(news, cat, feat, score)
    prompt_messages = []
    chunk_size = 1900
    for i in range(0, len(prompt), chunk_size):
        part = prompt[i : i + chunk_size]
        label = "**Prompt Grok** (vérification sur X, copier-coller) :\n" if i == 0 else ""
        prompt_messages.append({"content": f"{label}```text\n{part}\n```", "allowed_mentions": {"parse": []}})
    return [summary, *prompt_messages]


# --------------------------------------------------------------------------- analyse IA
def _pipeline_line(result: WorkflowResult) -> str:
    """Une ligne qui dit honnêtement ce que le workflow a fait (et n'a pas pu faire)."""
    bits = []
    if result.triage:
        bits.append(f"filtre : pertinence {result.triage.pertinence}, nouveauté {result.triage.nouveaute}")
    elif any(s.role == "triage" for s in result.stages):
        bits.append("filtre indisponible (analyse faite sans lui)")
    if result.web_search and result.research:
        bits.append(f"recherche web : {len(result.research.sources)} source(s)")
    else:
        bits.append("⚠ aucune recherche web")
    failed = [s for s in result.stages if not s.ok]
    if failed:
        bits.append("repli utilisé après un échec (limite de débit ou panne)")
    return " · ".join(bits)


def build_analysis_message(cat: Catalyst, score: ScoreResult, result: WorkflowResult) -> list[dict]:
    analysis = result.analysis
    assert analysis is not None
    listing = cat.listing
    symbol = listing.yahoo_symbol if listing else "?"
    ai = AI_VERDICTS.get(analysis.avis, analysis.avis)
    differs = ""
    bot = {Tier.A: "A_REGARDER_MAINTENANT", Tier.B: "A_SURVEILLER", Tier.C: "IGNORER"}[score.tier]
    if bot != analysis.avis:
        differs = f" — **diffère du bot (niveau {score.tier.value})**"
    bullets = lambda items: [f"• {x}" for x in items]  # noqa: E731
    fields = [
        _field("Ce qui se passe", [analysis.ce_qui_se_passe]),
        _field("Le signe à regarder", [analysis.le_signe]),
        _field("Comment l'interpréter", [analysis.interpretation]),
        _field("Comment les traders gèrent ce genre de cas", bullets(analysis.comment_les_traders_gerent)),
        _field("Pièges", bullets(analysis.pieges)),
        _field("À vérifier avant toute décision", bullets(analysis.a_verifier_avant)),
        _field("Ce qui invaliderait la lecture", [analysis.invalidation]),
    ]
    if analysis.faits_web:
        fields.append(_field("Faits trouvés sur le web", [f"• {f.fait} — <{f.source_url}>" for f in analysis.faits_web[:8]]))
    models = result.models_used() or "IA"
    embed = {
        "title": _trim(f"🧠 Analyse IA — {symbol} · avis : {ai}", 256),
        "description": _trim(f"{analysis.avis_raison}{differs}\nConfiance : {analysis.confiance}\n_{_pipeline_line(result)}_", 4096),
        "color": _COLORS[score.tier],
        "fields": fields,
        "footer": {"text": _trim(f"{models} · explication, pas un conseil financier · le niveau A/B/C reste celui du bot", 2048)},
    }
    return [{"embeds": [_fit_embed(embed)], "allowed_mentions": {"parse": []}}]


def build_triage_message(cat: Catalyst, score: ScoreResult, result: WorkflowResult) -> list[dict]:
    """Le filtre IA a jugé que l'analyse complète n'apporterait rien : message court, avec la raison."""
    triage = result.triage
    assert triage is not None
    symbol = cat.listing.yahoo_symbol if cat.listing else "?"
    lines = [f"🧹 **Filtre IA — {symbol} : pas d'analyse approfondie** (pertinence {triage.pertinence}, nouveauté {triage.nouveaute})", triage.raison]
    if triage.faits_cles:
        lines.append("Faits retenus : " + " · ".join(triage.faits_cles[:3]))
    lines.append(f"_{result.models_used() or 'IA'} · le niveau {score.tier.value} du bot reste inchangé_")
    return [{"content": _trim("\n".join(lines), 2000), "allowed_mentions": {"parse": []}}]


# --------------------------------------------------------------------------- halts
def build_halt_message(symbol: str, source: str, at_text: str) -> list[dict]:
    return [{"content": f"⏸ **Halt {source} : {symbol}** ({at_text}) — nouvelle probablement en attente.", "allowed_mentions": {"parse": []}}]


def build_us_halt_message(
    symbol: str,
    code: str | None,
    since_text: str,
    mcap_usd: float | None,
    last_price: float | None,
    adv_usd: float | None,
    regulator: str | None = None,
) -> list[dict]:
    what = halt_code_label(code) or (f"halt {regulator}" if regulator else "halt")
    lines = [
        f"⏸ **PRÉ-ALERTE HALT — {symbol}** · {what} · depuis {since_text}",
        f"Capitalisation {fmt_money(mcap_usd, 'USD')} · dernier prix {fmt_price(last_price)} · "
        f"{fmt_money(adv_usd, 'USD')}/jour échangés",
        "La bourse a gelé le titre : sur une petite capitalisation, un halt « nouvelle en attente » précède souvent "
        "un communiqué important. Le bot enverra l'alerte dès que le communiqué sort.",
    ]
    return [{"content": "\n".join(lines), "allowed_mentions": {"parse": []}}]


def build_gap_message(last: datetime, now: datetime) -> list[dict]:
    minutes = (now - last).total_seconds() / 60
    span = f"{fmt_time_et(last).split(' à ')[-1]} → {fmt_time_et(now).split(' à ')[-1]}"
    duration = f"{minutes / 60:.1f} h".replace(".", ",") if minutes >= 90 else f"{minutes:.0f} min"
    return [{
        "content": f"⚠️ **Catalyst Radar reprend après {duration} sans lecture** ({span}). Cause probable : mise en veille du PC "
        "ou réseau coupé. Les flux ne gardent que leurs derniers communiqués : ce qui est sorti pendant la pause a pu être perdu.",
        "allowed_mentions": {"parse": []},
    }]  # fmt: skip


MOVER_STATUS_LABELS = {
    "FILTERED": "écartée par le filtre de mots-clés",
    "REJECTED": "écartée (ticker non reconnu)",
    "SCORED": "notée",
    "NEW": "en cours d'analyse",
}


def build_mover_message(mover, news: dict | None, filing=None, *, status_label: str | None = None, name_ok: bool = True) -> list[dict]:  # noqa: ANN001
    """Scanner : action en forte hausse ET nouvelle (ou dépôt SEC) qui l'explique : la réaction du marché est confirmée."""
    rvol = f" · volume ×{fr_number(mover.rvol, 1)} une séance normale" if mover.rvol else ""
    cur = mover.currency or ""
    lines = [
        f"📈 **🟠 RÉACTION CONFIRMÉE — niveau B — {mover.symbol} · {mover.name}** : {fmt_pct(mover.change_pct / 100)} "
        f"aujourd'hui{rvol} · {fmt_money(mover.dollar_volume, cur)} échangés · cap. {fmt_money(mover.market_cap, cur)}",
        f"{PROFILE_LABELS['PROBABLE']} · certitude moyenne · horizon : jours à semaines",
    ]
    if news is not None:
        published = news.get("t_published")
        when = fmt_time_et(datetime.fromisoformat(published)) if published else "heure inconnue"
        status = f" — statut bot : {status_label}" if status_label else ""
        lines.append(f"Nouvelle : « {_trim(news['title'], 160)} » ({source_label(news.get('source') or '')}, {when}){status}")
        if not name_ok:
            lines.append("⚠ Le nom de la société n'apparaît pas dans le titre : vérifier que la nouvelle concerne bien ce titre.")
    elif filing is not None:
        when = fmt_time_et(filing.filed_at) if filing.filed_at else "heure inconnue"
        lines.append(f"Aucun communiqué dans nos fils, mais dépôt SEC : {filing.label()}, {when} — <{filing.url}>")
    lines.append(
        "Lecture : une forte hausse AVEC une nouvelle tend à se prolonger (dérive sur 1 à 3 mois, surtout petites caps) ; "
        "sans nouvelle, elle se retourne plus souvent (Chan 2003 ; Jiang et Zhu 2017). Tendance statistique, pas une garantie."
    )
    lines.append(
        "Pièges : entrer tard après un gros saut (attendre un repli ou une consolidation), communiqué promotionnel, "
        "financement annoncé dans la foulée. Petite taille et stop sous le plus bas du jour."
    )
    return [{"content": _trim("\n".join(lines), 2000), "allowed_mentions": {"parse": []}}]


# --------------------------------------------------------------------------- état du bot
def build_startup_message(feeds: int, min_tier: str, poll_seconds: int) -> list[dict]:
    return [{
        "content": f"🟢 **Catalyst Radar démarré** · {feeds} flux lus toutes les {poll_seconds} s · alerte à partir du niveau "
        f"{min_tier}. Un bilan arrive chaque jour de semaine après la clôture : s'il manque, le bot ne tournait pas.",
        "allowed_mentions": {"parse": []},
    }]  # fmt: skip


_STATUS_LABELS = {"FILTERED": "filtrées", "DUPLICATE": "doublons", "REJECTED": "sans ticker", "SCORED": "notées", "HALT_NOTICE": "avis de halt"}


def build_digest_message(
    summary,  # noqa: ANN001
    running_since: datetime | None,
    feeds_in_error: list[str],
    min_tier: str,
    overflows: list[tuple[str, datetime]] | None = None,
) -> list[dict]:
    """Bilan de fin de journée (voir outcomes/digest.py)."""
    s = summary
    tiers = " · ".join(f"{t} : {s.tiers.get(t, 0)}" for t in ("A", "B", "C"))
    statuses = ", ".join(f"{n} {_STATUS_LABELS.get(k, k.lower())}" for k, n in sorted(s.news_by_status.items(), key=lambda kv: -kv[1]))
    lines = [f"📋 **Bilan du {s.day.day} {_MONTHS_FR[s.day.month - 1]}** · {s.news_total} nouvelles lues ({statuses or 'aucune'})"]
    if getattr(s, "calendar_note", None):
        lines.append(f"🗓 {s.calendar_note} : peu de communiqués et de volume ce jour-là, c'est normal.")
    lines.append(f"Niveaux {tiers} · alertes envoyées : {s.alerts_sent}" + (f" (+{s.alerts_failed} non livrées)" if s.alerts_failed else ""))
    if s.alerts_sent == 0 and s.tiers.get("C"):
        why = ", ".join(f"{reason} ({n})" for reason, n in s.reasons_c)
        lines.append(f"Aucune nouvelle n'a atteint le niveau {min_tier}. Raisons principales : {why}.")
    for symbol, total, reason, title in s.best_c:
        lines.append(f"· {symbol} ({fr_number(total, 2)}) — {_trim(title, 90)} → _{reason}_")
    profiles = getattr(s, "profiles", {}) or {}
    if profiles:
        order = [("SUR", "sûrs"), ("PROBABLE", "probables"), ("PARI", "paris"), ("FAIBLE", "faibles")]
        lines.append("Profils des nouvelles notées : " + " · ".join(f"{label} {profiles.get(key, 0)}" for key, label in order))
    explained = getattr(s, "movers_explained", []) or []
    unexplained = getattr(s, "movers_unexplained", []) or []
    if explained or unexplained:
        lines.append(
            f"📈 Scanner : {len(explained) + len(unexplained)} fortes hausses échangeables, dont {len(explained)} avec une "
            f"nouvelle ou un dépôt SEC ({sum(1 for *_, a in explained if a)} alertées)."
        )
        for symbol, pct, why, _alerted in explained[:4]:
            lines.append(f"· {symbol} {fmt_pct(pct / 100)} — {_trim(why, 80)}")
        if unexplained:
            top = ", ".join(f"{sym} {fmt_pct(pct / 100)}" for sym, pct, _ in unexplained[:6])
            lines.append(f"Sans nouvelle dans nos fils (secteur, rumeur ou fil non lu) : {top}")
    if s.first_seen is not None and s.last_seen is not None:
        coverage = f"Nouvelles lues de {fmt_time_et(s.first_seen).split(' à ')[-1]} à {fmt_time_et(s.last_seen).split(' à ')[-1]}"
        if running_since is not None and running_since > s.first_seen:
            coverage += f" (redémarré à {fmt_time_et(running_since).split(' à ')[-1]})"
        lines.append(coverage + " : en dehors de cette plage, le bot ne lisait rien.")
    for a, b, minutes in getattr(s, "gaps", []) or []:
        duration = f"{minutes / 60:.1f} h".replace(".", ",") if minutes >= 90 else f"{minutes:.0f} min"
        lines.append(
            f"⚠️ Pause du bot : {fmt_time_et(a).split(' à ')[-1]} → {fmt_time_et(b).split(' à ')[-1]} ({duration}, "
            "veille du PC ou réseau coupé)"
        )
    if overflows:
        by_feed: dict[str, list[str]] = {}
        for feed, at in overflows:
            by_feed.setdefault(feed, []).append(fmt_time_et(at).split(" à ")[-1].replace(" HE", ""))
        detail = ", ".join(f"{feed} ×{len(times)} ({' '.join(times[:3])})" for feed, times in by_feed.items())
        lines.append(f"⚠️ Flux saturés (communiqués probablement perdus entre deux lectures) : {detail}")
    if feeds_in_error:
        lines.append("⚠️ Flux en erreur au dernier passage : " + ", ".join(feeds_in_error))
    lines.append("_Détail des nouvelles écartées et de ce qu'elles ont fait en bourse : `catalyst audit`._")
    return [{"content": _trim("\n".join(lines), 2000), "allowed_mentions": {"parse": []}}]


_MONTHS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"]


# --------------------------------------------------------------------------- envoi
class Notifier(Protocol):
    channel: str

    async def send(self, messages: list[dict]) -> tuple[bool, str | None]: ...


class DiscordNotifier:
    channel = "discord"

    def __init__(self, webhook_url: str, client: httpx.AsyncClient):
        self.webhook_url = webhook_url
        self.client = client

    async def send(self, messages: list[dict]) -> tuple[bool, str | None]:
        for payload in messages:
            for _attempt in range(3):
                try:
                    resp = await self.client.post(self.webhook_url, json=payload, params={"wait": "true"})
                except httpx.HTTPError as exc:
                    return False, repr(exc)
                if resp.status_code == 429:
                    try:
                        retry_after = float(resp.json().get("retry_after", 1.0))
                    except ValueError:
                        retry_after = 1.0
                    await asyncio.sleep(min(retry_after, 10.0))
                    continue
                if resp.is_success:
                    break
                return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
            else:
                return False, "rate limited"
        return True, None


def messages_to_text(messages: list[dict]) -> str:
    out: list[str] = []
    for msg in messages:
        if msg.get("content"):
            out.append(msg["content"])
        for embed in msg.get("embeds", []):
            out.append(f"## {embed.get('title', '')}  {embed.get('url', '')}")
            if embed.get("description"):
                out.append(embed["description"])
            for field in embed.get("fields", []):
                out.append(f"[{field['name']}]\n{field['value']}")
            if footer := embed.get("footer", {}).get("text"):
                out.append(f"— {footer}")
    return "\n".join(out)


class ConsoleNotifier:
    channel = "console"

    def __init__(self, stream=None):  # noqa: ANN001
        import sys

        self.stream = stream or sys.stdout

    async def send(self, messages: list[dict]) -> tuple[bool, str | None]:
        print("=" * 80, file=self.stream)
        print(messages_to_text(messages), file=self.stream)
        print("=" * 80, file=self.stream, flush=True)
        return True, None
