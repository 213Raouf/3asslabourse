"""Score final et niveau d'alerte A/B/C (fonction PURE : rejouable sur l'historique).

Deux chemins mènent au niveau A :
1. « Sûr et gros » : matériel + modèle chiffré + FRESH + activité confirmée (halt OU RVOL élevé) + liquidité OK
   + aucun drapeau grave (rachat surpris pendant un halt, gros contrat d'une petite société…).
2. « Sûr mais petit » (arbitrage de fusion) : rachat SIGNÉ, payé EN ESPÈCES, titre coté sous le prix offert avec un écart
   de 1,5 à 15 % : le gain est plafonné mais ~9 deals amicaux sur 10 se concluent. Le risque (chute si le deal échoue)
   est chiffré dans l'alerte.
B : matériel mais donnée partielle / retardée / non confirmée -> envoyé avec ses drapeaux
C : journalisé seulement (sert à la calibration)

Chaque score porte aussi une lecture en deux axes, affichée dans l'alerte : CERTITUDE (le scénario va-t-il se réaliser ?)
et POTENTIEL (combien peut-il rapporter ?) -> profil SÛR, PROBABLE, PARI ou FAIBLE. Les certitudes sont des estimations
a priori (taux documentés ou hypothèses explicites dans thresholds.yaml), à recalibrer avec les résultats mesurés.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from catalyst.config import ArbitrageConfig, PaperConfig, ProfileConfig, SectorMargins, Thresholds
from catalyst.models import (
    FLAG_LABELS_FR,
    SEVERE_FLAGS,
    Catalyst,
    EventType,
    Firmness,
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
_PLAYBOOKS = {
    EventType.TAKEOVER_TARGET: "RACHAT",
    EventType.REGULATORY_APPROVAL: "APPROBATION",
    EventType.CONTRACT_WIN: "CONTRAT",
    EventType.CLINICAL_RESULT: "ESSAI",
    EventType.MERGER: "FUSION",
}
_FIRMNESS_MATTERS = {EventType.TAKEOVER_TARGET, EventType.CONTRACT_WIN, EventType.MERGER}


@dataclass
class ArbitrageView:
    spread: float  # gain restant jusqu'au prix offert, si le deal se conclut
    firm: bool  # accord définitif signé (ou déjà approuvé par les actionnaires)
    cash: bool | None
    certitude: float
    downside: float | None  # perte si le deal échoue (retour au cours d'avant l'annonce), si l'annonce est récente
    annualized: float | None
    price_ok: bool  # le dernier prix reflète bien des échanges APRÈS l'annonce


def arbitrage_view(cat: Catalyst, feat: MarketFeatures, cfg: ArbitrageConfig) -> ArbitrageView | None:
    """Écart restant vers le prix offert pour la cible d'un rachat, et ce qu'on risque si le deal échoue."""
    offer = cat.offer_price_quote_ccy
    if not cfg.enabled or not offer or not feat.last_price or cat.event_type not in (
        EventType.TAKEOVER_TARGET, EventType.MERGER, EventType.SHAREHOLDER_VOTE,
    ):  # fmt: skip
        return None
    spread = offer / feat.last_price - 1
    firm = cat.firmness == Firmness.DEFINITIVE or cat.event_type == EventType.SHAREHOLDER_VOTE
    # Annonce du jour : le cours de référence (avant publication) est nettement sous le prix offert. Tant que le titre
    # n'a pas échangé APRÈS l'annonce (pré-marché sans transaction, halt), « l'écart » n'est que la prime : pas mesurable.
    announcement = feat.ref_price is not None and feat.ref_price < 0.9 * offer
    traded_after = feat.session_state == "OPEN" or Flag.EXTENDED_HOURS in feat.flags
    price_ok = feat.halt.status != HaltStatus.HALTED and (traded_after or not announcement)
    if not firm:
        certitude = cfg.certitude_not_definitive
    elif cat.offer_cash is True:
        certitude = cfg.certitude_cash_definitive
    else:
        certitude = cfg.certitude_other_definitive
    if spread > cfg.max_spread:
        certitude -= cfg.wide_spread_penalty  # un écart très large = le marché doute que le deal se fasse
    downside = feat.ref_price / feat.last_price - 1 if announcement and feat.ref_price else None
    annualized = None
    if cat.expected_close_months and spread > -1:
        annualized = (1 + spread) ** (12.0 / max(cat.expected_close_months, 1.0)) - 1
    return ArbitrageView(spread, firm, cat.offer_cash, max(0.05, min(certitude, 0.95)), downside, annualized, price_ok)


_BINARY_EVENTS = {EventType.CLINICAL_RESULT}  # le sens de la réaction est imprévisible : le volume seul ne confirme rien


def certitude_of(
    cat: Catalyst,
    activity: bool,
    flags: list[str],
    cfg: ProfileConfig,
    feat: MarketFeatures | None = None,
    big_and_firm: bool = False,
) -> tuple[float, str]:
    """Certitude a priori du scénario haussier attendu, et la raison principale en clair."""
    value = cfg.base_certitude.get(cat.event_type, 0.3)
    why: list[str] = []
    if cat.event_type in _FIRMNESS_MATTERS and cat.firmness != Firmness.DEFINITIVE:
        value -= cfg.not_definitive_penalty
        why.append("accord pas encore définitif")
    if big_and_firm:
        # Un contrat ferme qui pèse 65 % des revenus annuels n'a rien à voir avec une subvention de 200 k$ (GFG, 26/11)
        value += cfg.big_firm_bonus
        why.append("montant ferme très gros pour la taille de la société")
    # Le volume seul ne dit pas le SENS : il confirme si le cours ne baisse pas (ou si la bourse a gelé le titre)
    halted = feat is not None and feat.halt.status == HaltStatus.HALTED
    move = (feat.move_pct or 0) if feat is not None else 0
    direction_ok = move > 0 if cat.event_type in _BINARY_EVENTS else move >= 0
    if activity and (halted or direction_ok):
        value += cfg.activity_bonus
        why.append("halt « nouvelle en attente »" if halted else "marché qui confirme (volume élevé, cours en hausse)")
    if Flag.MARKET_DISAGREES in flags:
        value -= cfg.market_disagrees_penalty
        why.append("le titre baisse malgré la nouvelle")
    if cat.dilution_flag and cat.event_type != EventType.FINANCING:
        value -= 0.1
        why.append("dilution annoncée")
    if cat.event_type == EventType.FINANCING:
        why.append("financement : le sens attendu est la baisse")
    elif cat.event_type == EventType.CLINICAL_RESULT:
        why.append("résultat binaire, souvent revendu (6 sur 7 ont baissé de l'ouverture à la clôture en novembre 2026)")
    return max(0.05, min(value, 0.95)), "; ".join(why) or "taux a priori du type de nouvelle"


def profile_of(certitude: float, big: bool, cfg: ProfileConfig) -> str:
    if certitude >= cfg.sure_min:
        return "SUR"
    if certitude >= cfg.probable_min:
        return "PROBABLE"
    return "PARI" if big else "FAIBLE"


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

    # Lecture en deux axes : certitude et potentiel ---------------------------------------------------------
    pc = th.profile
    result.playbook = _PLAYBOOKS.get(cat.event_type, "AUTRE")
    big_and_firm = mat.has_monetary_model and mat.score >= pc.big_materiality and cat.firmness == Firmness.DEFINITIVE
    result.certitude, result.certitude_reason = certitude_of(cat, activity, result.flags, pc, feat, big_and_firm)
    spread = mat.components.get("spread_remaining")
    result.potential_pct = spread if spread is not None and spread > 0 else mat.expected_move_pct
    big = mat.score >= pc.big_materiality or (result.potential_pct or 0) >= pc.big_potential_pct
    result.profile = profile_of(result.certitude, big, pc)

    if result.tier == Tier.A and t.a_requires_sure_profile and result.profile != "SUR":
        result.tier = Tier.B
        result.reasons = [
            f"grosse nouvelle, mais certitude seulement {'moyenne' if result.certitude >= pc.probable_min else 'faible'} "
            f"({result.certitude_reason}) : le niveau A est réservé aux cas sûrs"
        ]

    arb = arbitrage_view(cat, feat, th.arbitrage)
    if arb is not None and arb.price_ok and arb.spread >= th.arbitrage.min_spread:
        _apply_arbitrage(result, arb, th, liquidity_ok, severe, pc)
    return result


def _apply_arbitrage(
    result: ScoreResult, arb: ArbitrageView, th: Thresholds, liquidity_ok: bool | None, severe: list[str], pc: ProfileConfig
) -> None:
    """Rachat signé coté sous le prix offert : gain plafonné mais probable (« sûr mais petit »)."""
    cfg = th.arbitrage
    result.playbook = "ARBITRAGE"
    result.certitude = round(arb.certitude, 3)
    result.potential_pct = arb.spread
    result.downside_pct = arb.downside
    result.annualized_pct = arb.annualized
    result.profile = profile_of(arb.certitude, False, pc)
    cash = {True: "en espèces", False: "en actions", None: "contrepartie non précisée (espèces ou actions ?)"}[arb.cash]
    firm = "accord définitif signé" if arb.firm else "proposition non encore signée"
    result.certitude_reason = f"{firm}, {cash} ; ~9 rachats amicaux signés sur 10 se concluent"
    blockers: list[str] = []
    if not arb.firm:
        blockers.append("rachat pas encore signé (proposition, lettre d'intention) : l'écart peut ne jamais se refermer")
    if arb.cash is not True:
        blockers.append("contrepartie pas clairement en espèces : l'écart dépend aussi du cours de l'acheteur")
    if arb.spread > cfg.max_spread:
        blockers.append(f"écart très large ({arb.spread:.0%}) : le marché doute que le deal se fasse".replace(".", ","))
    if arb.annualized is not None and arb.annualized < cfg.min_annualized:
        blockers.append(
            f"écart modeste : {arb.annualized:.1%} par an d'ici la clôture prévue (< {cfg.min_annualized:.0%}), "
            "à peine mieux qu'un placement sans risque pour un risque d'échec réel".replace(".", ",")
        )
    elif arb.annualized is None and arb.spread < cfg.min_spread_no_date:
        blockers.append(f"écart modeste ({arb.spread:.1%}) et date de clôture inconnue".replace(".", ","))
    if liquidity_ok is not True:
        blockers.append("titre trop peu échangé" if liquidity_ok is False else "liquidité inconnue")
    if severe:
        blockers.append("donnée critique douteuse : " + ", ".join(FLAG_LABELS_FR.get(f, f) for f in severe))
    if Flag.STALE_QUOTE in result.flags:
        blockers.append("dernière transaction ancienne : l'écart affiché peut être faux")
    if not blockers:
        result.tier, result.reasons = Tier.A, []
    elif result.tier == Tier.C and arb.firm and liquidity_ok is not False and not severe:
        result.tier, result.reasons = Tier.B, blockers
    elif result.tier != Tier.A:
        result.reasons = blockers + [r for r in result.reasons if r not in blockers]
