"""Bilan de la journée envoyé après la clôture : ce que le bot a lu, noté, alerté, et pourquoi il n'a rien envoyé.

Deux usages :
- répondre d'avance à « pourquoi zéro alerte aujourd'hui ? » (meilleures nouvelles notées C et leur raison) ;
- rendre visibles les arrêts du bot : s'il n'a pas tourné, le bilan n'arrive pas (les 23 et 25/11, personne ne l'a vu).
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from catalyst.store.db import Database
from catalyst.timeutil import ET, UTC, iso, market_calendar_note, parse_iso


@dataclass
class DaySummary:
    day: date
    news_by_status: dict[str, int] = field(default_factory=dict)
    tiers: dict[str, int] = field(default_factory=dict)
    alerts_sent: int = 0
    alerts_failed: int = 0
    reasons_c: list[tuple[str, int]] = field(default_factory=list)  # raison principale des niveaux C, la plus fréquente d'abord
    best_c: list[tuple[str, float, str, str]] = field(default_factory=list)  # (ticker, score, raison, titre)
    first_seen: datetime | None = None  # couverture réelle de la journée (même après un redémarrage)
    last_seen: datetime | None = None
    calendar_note: str | None = None  # « Wall Street fermée (Thanksgiving) », « Wall Street ferme à 13 h »
    gaps: list[tuple[datetime, datetime, float]] = field(default_factory=list)  # pauses du bot (veille, réseau)
    profiles: dict[str, int] = field(default_factory=dict)  # SUR / PROBABLE / PARI / FAIBLE (notes du jour)
    movers_explained: list[tuple[str, float, str, bool]] = field(default_factory=list)  # (ticker, %, explication, alerté)
    movers_unexplained: list[tuple[str, float, str]] = field(default_factory=list)  # (ticker, %, nom)

    @property
    def news_total(self) -> int:
        return sum(self.news_by_status.values())


def _day_bounds(day: date) -> tuple[str, str]:
    start = datetime.combine(day, datetime.min.time(), tzinfo=ET).astimezone(UTC)
    return iso(start) or "", iso(start + timedelta(days=1)) or ""


def why_not_b(score: dict, b_min_materiality: float) -> str:
    """Ce qui a empêché le niveau B (mêmes conditions que quant/score.py), et non la 1re raison listée (qui vise le A)."""
    materiality = float(score.get("materiality") or 0.0)
    if materiality < b_min_materiality:
        return f"nouvelle trop petite pour la société (matérialité < {b_min_materiality:.2f})".replace(".", ",")
    if score.get("priced_in") == "PRICED_IN":
        return "le titre avait déjà fait le mouvement"
    if score.get("liquidity_ok") is False:
        return "titre trop peu échangé"
    return "autre (voir l'alerte)"


def summarize_day(db: Database, day: date, top: int = 3, b_min_materiality: float = 0.35) -> DaySummary:
    start, end = _day_bounds(day)
    summary = DaySummary(day=day)
    for r in db.query("SELECT status, COUNT(*) n FROM news WHERE t_seen >= ? AND t_seen < ? GROUP BY status", (start, end)):
        summary.news_by_status[r["status"]] = int(r["n"])
    bounds = db.query("SELECT MIN(t_seen) a, MAX(t_seen) b FROM news WHERE t_seen >= ? AND t_seen < ?", (start, end))
    if bounds and bounds[0]["a"]:
        summary.first_seen, summary.last_seen = parse_iso(bounds[0]["a"]), parse_iso(bounds[0]["b"])
    scores = db.query(
        "SELECT s.tier, s.total, s.data, c.symbol, n.title FROM scores s JOIN catalysts c ON c.id = s.catalyst_id "
        "JOIN news n ON n.id = c.news_id WHERE s.created_at >= ? AND s.created_at < ? AND COALESCE(s.origin, 'live') != 'recheck'",
        (start, end),
    )
    summary.tiers = dict(Counter(r["tier"] for r in scores))
    summary.profiles = dict(Counter(json.loads(r["data"]).get("profile") or "?" for r in scores))
    summary.calendar_note = market_calendar_note(day)
    for r in db.query("SELECT payload FROM alerts WHERE kind = 'gap' AND t_alert >= ? AND t_alert < ? ORDER BY t_alert", (start, end)):
        try:
            g = json.loads(r["payload"] or "{}")
            a, b = parse_iso(g.get("from")), parse_iso(g.get("to"))
        except (ValueError, TypeError):
            continue
        if a and b:
            summary.gaps.append((a, b, float(g.get("minutes") or (b - a).total_seconds() / 60)))
    for r in db.query("SELECT symbol, change_pct, name, explanation, alerted FROM movers WHERE day = ? ORDER BY change_pct DESC", (day.isoformat(),)):
        if r["explanation"] and "dépôt de routine" not in r["explanation"]:
            summary.movers_explained.append((r["symbol"], float(r["change_pct"] or 0), r["explanation"], bool(r["alerted"])))
        else:
            summary.movers_unexplained.append((r["symbol"], float(r["change_pct"] or 0), r["name"] or ""))
    reasons: Counter[str] = Counter()
    best: list[tuple[str, float, str, str]] = []
    for r in scores:
        if r["tier"] != "C":
            continue
        main = why_not_b(json.loads(r["data"]), b_min_materiality)
        reasons[main] += 1
        best.append((r["symbol"] or "?", float(r["total"] or 0), main, r["title"]))
    summary.reasons_c = reasons.most_common(4)
    summary.best_c = sorted(best, key=lambda t: -t[1])[:top]
    for r in db.query(
        "SELECT delivered, COUNT(*) n FROM alerts WHERE kind = 'catalyst' AND t_alert >= ? AND t_alert < ? GROUP BY delivered",
        (start, end),
    ):
        if int(r["delivered"]):
            summary.alerts_sent = int(r["n"])
        else:
            summary.alerts_failed = int(r["n"])
    return summary
