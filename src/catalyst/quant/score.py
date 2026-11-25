"""Score final et niveau d'alerte A/B/C (fonction PURE : rejouable sur l'historique).

A : matériel + modèle chiffré + FRESH + activité confirmée (halt OU RVOL élevé) + liquidité OK + aucun drapeau grave
B : matériel mais donnée partielle / retardée / non confirmée -> envoyé avec ses drapeaux
C : journalisé seulement (sert à la calibration)
"""

from __future__ import annotations

import math

from catalyst.config import PaperConfig, SectorMargins, Thresholds
from catalyst.models import (
    FLAG_LABELS_FR,
    SEVERE_FLAGS,
    Catalyst,
    Flag,
    HaltStatus,
    MarketFeatures,
    PricedIn,
    RiskPlan,
    ScoreResult,
    Tier,
)
from catalyst.quant.materiality import compute_materiality
from catalyst.quant.priced_in import classify_priced_in

_PRICED_IN_REASONS = {
    PricedIn.PARTIAL: "le titre a déjà en partie réagi depuis la publication",
    PricedIn.PRICED_IN: "le titre a déjà fait l'essentiel du mouvement (ou cote déjà au prix d'offre)",
    PricedIn.UNKNOWN: "impossible de mesurer la réaction depuis la publication",
}
_FRESHNESS = {PricedIn.FRESH: 1.0, PricedIn.PARTIAL: 0.6, PricedIn.UNKNOWN: 0.7, PricedIn.PRICED_IN: 0.1}


def risk_plan(feat: MarketFeatures, th: Thresholds, paper: PaperConfig, max_position_usd: float | None) -> RiskPlan | None:
    if not feat.atr or not feat.last_price or not feat.fx_to_usd:
        return None
    stop = feat.last_price - th.risk.stop_atr_multiple * feat.atr
    risk_per_share = feat.last_price - stop
    if stop <= 0 or risk_per_share <= 0:
        return None
    by_risk = paper.risk_budget_usd / (risk_per_share * feat.fx_to_usd)
    candidates = [by_risk]
    if max_position_usd:
        candidates.append(max_position_usd / (feat.last_price * feat.fx_to_usd))
    return RiskPlan(
        entry=feat.last_price,
        stop=stop,
        risk_per_share=risk_per_share,
        max_shares=max(0, math.floor(min(candidates))),
        max_position_usd=max_position_usd,
        currency=feat.quote_currency,
    )


def score_event(
    cat: Catalyst,
    feat: MarketFeatures,
    th: Thresholds,
    margins: SectorMargins,
    paper: PaperConfig,
) -> ScoreResult:
    mat = compute_materiality(cat, feat, th.materiality, margins)
    spread = mat.components.get("spread_remaining")
    priced_in = classify_priced_in(feat, th.priced_in, mat.expected_move_pct, spread, cat.event_type)

    activity = feat.halt.status == HaltStatus.HALTED or (feat.rvol is not None and feat.rvol >= th.rvol.high)
    exchange = cat.listing.exchange if cat.listing else "OTC"
    min_adv = th.liquidity.min_adv_usd.get(exchange, max(th.liquidity.min_adv_usd.values(), default=0))
    liquidity_ok = None if feat.adv20_usd is None else feat.adv20_usd >= min_adv
    max_position = feat.adv20_usd * th.liquidity.max_position_pct_adv if feat.adv20_usd else None

    result = ScoreResult(
        materiality=round(mat.score, 4),
        has_monetary_model=mat.has_monetary_model,
        components=mat.components,
        firmness_factor=mat.firmness_factor,
        expected_move_pct=mat.expected_move_pct,
        priced_in=priced_in,
        activity_confirmed=activity,
        liquidity_ok=liquidity_ok,
        max_position_usd=max_position,
        risk=risk_plan(feat, th, paper, max_position),
    )
    for flag in [*cat.flags, *feat.flags, *mat.flags]:
        result.add_flag(flag)
    if liquidity_ok is False:
        result.add_flag(Flag.LIQUIDITY_LOW)
    if feat.last_price is not None and feat.last_price < th.liquidity.penny_price:
        result.add_flag(Flag.PENNY_STOCK)
    if feat.move_atr is not None and feat.move_atr <= th.priced_in.market_disagrees_atr:
        result.add_flag(Flag.MARKET_DISAGREES)

    severe = sorted(SEVERE_FLAGS.intersection(result.flags))
    t = th.tiers
    model_ok = mat.has_monetary_model or cat.event_type in t.a_without_monetary_model
    reasons: list[str] = []
    if mat.score < t.a_min_materiality:
        reasons.append(
            f"nouvelle pas assez grosse pour cette société (matérialité {mat.score:.2f} < {t.a_min_materiality:.2f})".replace(".", ",")
        )
    if not model_ok:
        reasons.append("aucun montant à confronter à la taille de la société (type d'événement sans modèle chiffré)")
    if priced_in != PricedIn.FRESH:
        # « déjà intégré » est LA raison principale quand elle s'applique : elle passe en tête
        reasons.insert(0 if priced_in == PricedIn.PRICED_IN else len(reasons), _PRICED_IN_REASONS[priced_in])
    if not activity:
        if feat.session_state in ("PRE", "POST", "CLOSED"):
            reasons.append("marché fermé : la réaction (volume, variation) ne peut pas encore être confirmée")
        elif feat.rvol is None:
            reasons.append("réaction non confirmée (pas de halt, volume relatif indisponible)")
        else:
            reasons.append(f"réaction non confirmée : volume {feat.rvol:.1f}× la normale (< {th.rvol.high:.0f}×), pas de halt")
    if liquidity_ok is not True:
        reasons.append("titre trop peu échangé pour entrer/sortir proprement" if liquidity_ok is False else "liquidité inconnue")
    if severe:
        reasons.append("donnée critique douteuse : " + ", ".join(FLAG_LABELS_FR.get(f, f) for f in severe))

    if (
        mat.score >= t.a_min_materiality
        and model_ok
        and priced_in == PricedIn.FRESH
        and activity
        and liquidity_ok is True
        and not severe
    ):
        result.tier = Tier.A
        reasons = []
    elif mat.score >= t.b_min_materiality and priced_in != PricedIn.PRICED_IN and liquidity_ok is not False:
        result.tier = Tier.B
    else:
        result.tier = Tier.C
    result.reasons = reasons

    total = mat.score * _FRESHNESS[priced_in] * (1.15 if activity else 1.0)
    result.total = round(min(total, 1.0), 4)
    return result
