"""Liste « À analyser » du soir : les meilleures nouvelles depuis le bilan précédent, une ligne par titre, classées."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from catalyst.config import QualityConfig
from catalyst.market.fx import FxRates
from catalyst.models import MarketFeatures, ScoreResult
from catalyst.notify.format import EVENT_LABELS, fmt_money, fmt_pct
from catalyst.quant.quality import is_big_enough, mover_priority, news_priority
from catalyst.store.db import Database
from catalyst.timeutil import iso
from catalyst.verify import Verification, load

TEXT_CHARS = 1500  # extrait du communiqué lu par l'IA
_CHECKS = {
    "CONTRACT_WIN": "montant ferme ou « jusqu'à », durée, et part dans les revenus annuels",
    "TAKEOVER_TARGET": "accord signé ou simple offre, paiement en espèces ou en actions, autorisations restantes",
    "MERGER": "qui détient quoi après la fusion, et si un financement dilutif l'accompagne",
    "REGULATORY_APPROVAL": "approbation attendue ou surprise, restrictions, et trésorerie (émission d'actions probable ?)",
    "REGULATORY_MILESTONE": "ce n'est pas une approbation : quelle est la prochaine date ?",
    "CLINICAL_RESULT": "objectif principal atteint ou non, taille de l'essai, et trésorerie",
    "STRATEGIC_REVIEW": "qui la lance, et si une offre existe déjà",
    "EARNINGS": "prévisions relevées ou non, et si la hausse vient d'un gain exceptionnel",
}
_DEFAULT_CHECK = "la source, puis si une émission d'actions est en cours ou probable"


@dataclass
class Candidate:
    symbol: str
    name: str
    priority: float
    headline: str
    why: list[str]
    check: str
    url: str | None = None
    news_id: int | None = None
    text: str = ""
    verified: str = ""  # ligne « Recoupée » / « À confirmer »
    alerted: bool = False  # déjà reçu en direct
    change_pct: float | None = None
    facts: dict = field(default_factory=dict)


def build_shortlist(db: Database, since: datetime, fx: FxRates, cfg: QualityConfig) -> list[Candidate]:
    """Toutes les candidates au-dessus de la priorité minimale, la meilleure d'abord."""
    found: dict[str, Candidate] = {}
    for c in _from_news(db, since, cfg):
        if c.symbol not in found or c.priority > found[c.symbol].priority:
            found[c.symbol] = c
    for c in _from_movers(db, since, fx, cfg, found):
        found[c.symbol] = c
    return sorted((c for c in found.values() if c.priority >= cfg.min_priority), key=lambda c: -c.priority)


def _from_news(db: Database, since: datetime, cfg: QualityConfig) -> list[Candidate]:
    rows = db.query(
        "SELECT s.tier, s.data score, sn.data snap, c.id cid, c.symbol, c.event_type, n.id news_id, n.title, n.url, n.body, n.summary, "
        "EXISTS (SELECT 1 FROM alerts a WHERE a.news_id = n.id AND a.kind = 'catalyst' AND a.delivered = 1) alerted "
        "FROM scores s JOIN catalysts c ON c.id = s.catalyst_id JOIN news n ON n.id = c.news_id JOIN snapshots sn ON sn.id = s.snapshot_id "
        "WHERE s.created_at >= ? AND s.tier IS NOT NULL ORDER BY s.id",
        (iso(since),),
    )
    good = {r["cid"] for r in rows if r["tier"] in ("A", "B")}
    latest = {r["cid"]: r for r in rows if r["cid"] in good}  # la dernière mesure dit ce que le marché en a fait
    out = []
    for r in latest.values():
        feat, score = MarketFeatures.model_validate_json(r["snap"]), ScoreResult.model_validate_json(r["score"])
        if not is_big_enough(feat.market_cap_usd, feat.adv20_usd, cfg):
            continue
        check = load(db, f"news:{r['news_id']}") or Verification()
        if check.state == "REJETEE":  # contredite, recyclée ou mauvaise société : jamais montrée
            continue
        why = [_event_label(r["event_type"])]
        if score.activity_confirmed:
            why.append("réaction confirmée par le marché")
        if feat.move_pct is not None:
            why.append(f"{fmt_pct(feat.move_pct)} depuis la nouvelle")
        why.append(f"société de {fmt_money(feat.market_cap_usd, 'USD')}")
        out.append(Candidate(
            symbol=r["symbol"], name=feat.long_name or r["symbol"], priority=news_priority(feat, score), headline=r["title"], why=why,
            check=_CHECKS.get(r["event_type"], _DEFAULT_CHECK), url=r["url"], news_id=r["news_id"],
            text=(r["body"] or r["summary"] or "")[:TEXT_CHARS], alerted=bool(r["alerted"]), verified=check.line(),
            facts={
                "verification": check.state, "type": r["event_type"], "capitalisation_usd": feat.market_cap_usd, "echange_par_jour_usd": feat.adv20_usd,
                "variation_depuis_la_nouvelle": feat.move_pct, "volume_relatif": feat.rvol, "reaction_confirmee": score.activity_confirmed,
                "taille_de_la_nouvelle_0_a_1": score.materiality, "drapeaux": score.flags,
            },
        ))  # fmt: skip
    return out


def _from_movers(db: Database, since: datetime, fx: FxRates, cfg: QualityConfig, news: dict[str, Candidate]) -> list[Candidate]:
    """Hausses du jour expliquées par une nouvelle ou un dépôt SEC. Sans explication, il n'y a rien à analyser."""
    rows = db.query(
        "SELECT m.*, n.title, n.url, n.body, n.summary, (SELECT c.event_type FROM catalysts c WHERE c.news_id = m.news_id LIMIT 1) event_type "
        "FROM movers m LEFT JOIN news n ON n.id = m.news_id WHERE m.t_seen >= ? AND m.explanation IS NOT NULL "
        "AND m.explanation NOT LIKE '%dépôt de routine%' ORDER BY m.id",
        (iso(since),),
    )
    out = []
    for r in rows:
        rate = fx.to_usd("CAD" if r["region"] == "ca" else "USD")[0] or 0
        volume, cap = (r["dollar_volume"] or 0) * rate, (r["market_cap"] or 0) * rate
        if not is_big_enough(cap, volume, cfg):
            continue
        filing = r["news_id"] is None
        check = None if filing else load(db, f"news:{r['news_id']}")
        if check is not None and check.state == "REJETEE":
            continue
        if filing:
            verified = "🟡 **À confirmer** : dépôt officiel à la SEC, mais le bot n'a pas lu son contenu"
        else:
            verified = check.line() if check else "🟡 **À confirmer** : nouvelle pas relue, et le lien avec la hausse est supposé"
        scored = news.get(r["symbol"])
        change = float(r["change_pct"] or 0)
        why = [f"{fmt_pct(change / 100)} dans la séance", f"volume ×{(r['rvol'] or 0):.1f} la normale".replace(".", ",")]
        why.append(f"société de {fmt_money(cap, 'USD')}")
        if change > 80:
            why.append("⚠ l'essentiel du mouvement est peut-être déjà fait")
        out.append(Candidate(
            symbol=r["symbol"], name=r["name"] or r["symbol"], headline=r["title"] or f"Dépôt SEC {r['explanation']}", why=why,
            priority=mover_priority(change, volume, scored.priority if scored else None, known_cause=not filing),
            check="lire le dépôt SEC : le bot ne connaît que son type" if filing else _CHECKS.get(r["event_type"] or "", _DEFAULT_CHECK),
            url=r["url"] or _sec_url(r["symbol"]), news_id=r["news_id"], text=(r["body"] or r["summary"] or "")[:TEXT_CHARS],
            alerted=bool(r["alerted"]) or bool(scored and scored.alerted), change_pct=change, verified=verified,
            facts={
                "verification": check.state if check else "A_CONFIRMER", "type": r["event_type"] or ("dépôt SEC, contenu non lu" if filing else None), "capitalisation_usd": cap,
                "echange_aujourdhui_usd": volume, "hausse_du_jour_pct": change, "volume_relatif": r["rvol"],
            },
        ))  # fmt: skip
    return out


def _sec_url(symbol: str) -> str:
    return f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={symbol}&type=8-K"


def _event_label(event_type: str) -> str:
    return next((label for kind, label in EVENT_LABELS.items() if kind.value == event_type), "Autre")
