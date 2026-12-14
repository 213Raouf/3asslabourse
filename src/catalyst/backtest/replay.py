"""Rejeu hors-ligne : « si j'avais utilisé CES seuils, quelles alertes auraient été envoyées, et avec quels résultats ? »

Le scoring est une fonction pure de (catalyseur vérifié, mesures de marché stockées, seuils) :
on peut donc ajuster config/thresholds.yaml et rejouer tout l'historique sans aucun appel réseau.
"""

from __future__ import annotations

import statistics
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from catalyst.config import AppConfig
from catalyst.extract.deterministic import parse, rules_extraction, ticker_context
from catalyst.extract.validate import build_catalyst, check_name
from catalyst.market.fx import FxRates
from catalyst.models import Catalyst, MarketFeatures, NewsItem, ScoreResult, SourceTier
from catalyst.quant.score import score_event
from catalyst.store.db import Database
from catalyst.timeutil import parse_iso


@dataclass
class ReplayRow:
    score_id: int
    symbol: str | None
    title: str
    event_type: str
    old_tier: str
    new: ScoreResult
    returns: dict[str, float | None] = field(default_factory=dict)


def _news_item(db: Database, news_id: int) -> NewsItem:
    r = db.get_news(news_id)
    return NewsItem(
        source=r["source"],
        source_tier=SourceTier(r["source_tier"] or "OFFICIAL_WIRE"),
        external_id=r["external_id"],
        url=r["url"],
        title=r["title"],
        summary=r["summary"] or "",
        body=r["body"] or "",
        t_published=parse_iso(r["t_published"]),
        t_seen=parse_iso(r["t_seen"]),
        db_id=int(r["id"]),
    )


def _reextract(db: Database, cfg: AppConfig, old: Catalyst, feat: MarketFeatures, news_id: int) -> Catalyst:
    """Ré-extraction par les règles seules (utile après avoir amélioré les regex)."""
    item = _news_item(db, news_id)
    det = parse(item)
    priority = cfg.settings.listing.exchange_priority
    rules = rules_extraction(det, priority)
    cat = build_catalyst(item, det, None, priority=priority, rules_confidence=rules.confidence)
    check_name(cat, feat.long_name, context=ticker_context(item, det.issuer_pos))
    fx = FxRates(cfg.settings.fx, live=False)
    if cat.monetary_value and cat.currency:
        if old.monetary_value and old.value_usd and old.currency == cat.currency:
            cat.value_usd = cat.monetary_value * old.value_usd / old.monetary_value
        else:
            rate, _ = fx.to_usd(cat.currency)
            cat.value_usd = cat.monetary_value * rate if rate else None
    if cat.offer_price_per_share:
        if old.offer_price_per_share and old.offer_price_quote_ccy and old.offer_currency == cat.offer_currency:
            cat.offer_price_quote_ccy = cat.offer_price_per_share * old.offer_price_quote_ccy / old.offer_price_per_share
        else:
            cat.offer_price_quote_ccy = cat.offer_price_per_share
    return cat


def replay(db: Database, cfg: AppConfig, since: datetime | None = None, reextract: bool = False) -> list[ReplayRow]:
    rows: list[ReplayRow] = []
    events = db.scored_events(since)
    outcomes = db.outcomes_for([int(e["score_id"]) for e in events])
    for e in events:
        if e["snapshot_data"] is None:
            continue
        cat = Catalyst.model_validate_json(e["catalyst_data"])
        feat = MarketFeatures.model_validate_json(e["snapshot_data"])
        if reextract:
            cat = _reextract(db, cfg, cat, feat, int(e["news_id"]))
            if cat.rejected:
                continue
        new = score_event(cat, feat, cfg.thresholds, cfg.margins, cfg.settings.paper)
        rets = {h: (o["ret_entry"] if o["status"] == "DONE" else None) for h, o in outcomes.get(int(e["score_id"]), {}).items()}
        rows.append(
            ReplayRow(
                score_id=int(e["score_id"]),
                symbol=e["symbol"],
                title=e["title"],
                event_type=e["event_type"],
                old_tier=e["tier"],
                new=new,
                returns=rets,
            )
        )
    return rows


def replay_report(rows: list[ReplayRow], horizon: str = "1d") -> str:
    out = ["# Rejeu avec les seuils actuels", "", f"Événements rejoués : {len(rows)}", ""]
    transitions = Counter((r.old_tier, r.new.tier.value) for r in rows)
    out += ["## Changements de niveau (ancien → nouveau)", "", "| ancien \\ nouveau | A | B | C |", "|---|---|---|---|"]
    for old in ("A", "B", "C"):
        out.append(f"| {old} | {transitions[(old, 'A')]} | {transitions[(old, 'B')]} | {transitions[(old, 'C')]} |")
    out += ["", f"## Rendement à l'horizon {horizon} selon le NOUVEAU niveau", "", "| Niveau | n | moyenne | médiane | % positifs |", "|---|---|---|---|---|"]
    for tier in ("A", "B", "C"):
        values = [r.returns.get(horizon) for r in rows if r.new.tier.value == tier]
        values = [v for v in values if v is not None]
        if not values:
            out.append(f"| {tier} | 0 | n/d | n/d | n/d |")
            continue
        hit = sum(v > 0 for v in values) / len(values)
        out.append(
            f"| {tier} | {len(values)} | {statistics.fmean(values) * 100:+.1f} % | "
            f"{statistics.median(values) * 100:+.1f} % | {hit * 100:.0f} % |"
        )
    changed = [r for r in rows if r.old_tier != r.new.tier.value]
    if changed:
        out += ["", "## Détail des changements", ""]
        for r in changed[:30]:
            ret = r.returns.get(horizon)
            ret_s = f"{ret * 100:+.1f} %" if ret is not None else "n/d"
            out.append(f"- {r.old_tier} → {r.new.tier.value} · {r.symbol} · {ret_s} · {r.title[:80]}")
    out.append("")
    return "\n".join(out)
