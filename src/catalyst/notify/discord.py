"""Alertes Discord (webhook).

Message 1 : verdict en une ligne + les 4 feux (capitalisation, halt, réaction, liquidité) + détails chiffrés.
Message 2 : prompt Grok (vérification sur X), facile à copier.
Message 3 : analyse IA (arrive ensuite, ~1-2 min) : signe, interprétation, gestion typique, pièges, sources.
Suivi     : quand une alerte reçue hors séance ou pendant un halt peut enfin être mesurée.
"""

from __future__ import annotations

import asyncio
import logging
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
    cap_bucket,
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


def verdict_reason(feat: MarketFeatures, score: ScoreResult) -> str:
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

    fields = [
        _field("Les 4 feux (à lire dans l'ordre)", four_lights(feat, score)),
        _field("Catalyseur", catalyst_lines, inline=True),
        _field("Taille de la nouvelle", materiality_lines, inline=True),
        _field("Prix", market_lines),
    ]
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
        header = (
            f"**{VERDICTS[score.tier]} — niveau {score.tier.value} — {listing.yahoo_symbol} · {display_name(cat, feat)}**\n"
            f"{verdict_reason(feat, score)}\n"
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
    symbol: str, code: str | None, since_text: str, mcap_usd: float | None, last_price: float | None, adv_usd: float | None
) -> list[dict]:
    lines = [
        f"⏸ **PRÉ-ALERTE HALT — {symbol}** · {halt_code_label(code) or 'halt'} · depuis {since_text}",
        f"Capitalisation {fmt_money(mcap_usd, 'USD')} · dernier prix {fmt_price(last_price)} · "
        f"{fmt_money(adv_usd, 'USD')}/jour échangés",
        "La bourse a gelé le titre : sur une petite capitalisation, un halt « nouvelle en attente » précède souvent "
        "un communiqué important. Le bot enverra l'alerte dès que le communiqué sort.",
    ]
    return [{"content": "\n".join(lines), "allowed_mentions": {"parse": []}}]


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
