"""Rapport de performance : latence, entonnoir, rendements par niveau, faux positifs, manqués."""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import datetime

from catalyst.store.db import Database
from catalyst.timeutil import iso, parse_iso

HORIZONS = ["open15m", "15m", "60m", "eod", "1d", "5d"]  # open15m : signaux hors séance seulement


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[index]


def _pct(value: float | None) -> str:
    return "n/d" if value is None else f"{value * 100:+.1f} %"


def _secs(value: float | None) -> str:
    if value is None:
        return "n/d"
    if value < 120:
        return f"{value:.0f} s"
    if value < 7200:
        return f"{value / 60:.1f} min"
    if value < 172800:
        return f"{value / 3600:.1f} h"
    return f"{value / 86400:.1f} j"


def summarize(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"n": 0, "mean": None, "median": None, "hit": None}
    return {
        "n": len(values),
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
        "hit": sum(v > 0 for v in values) / len(values),
    }


def build_report(
    db: Database,
    since: datetime | None = None,
    *,
    fp_threshold: float = 0.02,
    missed_threshold: float = 0.10,
    origin: str = "live",
) -> str:
    since_iso = iso(since) if since else "0000"
    out: list[str] = ["# Rapport Catalyst Radar", "", f"Période : depuis {since_iso if since else 'le début'}", ""]

    # 1. Entonnoir ------------------------------------------------------------------------
    status_counts = {r["status"]: r["n"] for r in db.query(
        "SELECT status, COUNT(*) AS n FROM news WHERE t_seen >= ? GROUP BY status", (since_iso,))}  # fmt: skip
    tier_counts = {r["tier"]: r["n"] for r in db.query(
        "SELECT tier, COUNT(*) AS n FROM scores WHERE origin = ? AND created_at >= ? GROUP BY tier", (origin, since_iso))}  # fmt: skip
    total = sum(status_counts.values())
    out += ["## 1. Entonnoir", "", "| Étape | Nombre |", "|---|---|", f"| Nouvelles uniques vues | {total} |"]
    for status in ("DUPLICATE", "FILTERED", "HALT_NOTICE", "REJECTED", "SCORED", "ERROR"):
        out.append(f"| {status} | {status_counts.get(status, 0)} |")
    for tier in ("A", "B", "C"):
        out.append(f"| Niveau {tier} | {tier_counts.get(tier, 0)} |")
    out.append("")

    # 2. Latence --------------------------------------------------------------------------
    per_source: dict[str, list[float]] = defaultdict(list)
    for r in db.query(
        "SELECT source, t_published, t_seen FROM news WHERE t_published IS NOT NULL AND t_seen >= ? "
        "AND status != 'DUPLICATE'",
        (since_iso,),
    ):
        pub, seen = parse_iso(r["t_published"]), parse_iso(r["t_seen"])
        if pub and seen:
            per_source[r["source"]].append((seen - pub).total_seconds())
    out += ["## 2. Latence de détection (publication → vue)", "", "| Source | n | médiane | p90 |", "|---|---|---|---|"]
    for source, values in sorted(per_source.items()):
        out.append(f"| {source} | {len(values)} | {_secs(percentile(values, 0.5))} | {_secs(percentile(values, 0.9))} |")
    alerts = db.query(
        "SELECT latency_seconds, delivered FROM alerts WHERE kind = 'catalyst' AND t_alert >= ?", (since_iso,)
    )
    latencies = [r["latency_seconds"] for r in alerts if r["latency_seconds"] is not None]
    delivered = sum(r["delivered"] for r in alerts)
    out += [
        "",
        f"Alertes envoyées : {len(alerts)} (livrées : {delivered}) · latence publication → alerte : "
        f"médiane {_secs(percentile(latencies, 0.5))}, p90 {_secs(percentile(latencies, 0.9))}",
        "",
        "⚠ Une latence élevée vient souvent du flux RSS lui-même (pubDate vs mise en ligne) : comparer les sources.",
        "",
    ]

    # 3. Rendements par niveau ------------------------------------------------------------------
    events = db.scored_events(since, origin=origin)
    outcomes = db.outcomes_for([int(e["score_id"]) for e in events])
    returns: dict[tuple[str, str], list[float]] = defaultdict(list)
    mfe: dict[tuple[str, str], list[float]] = defaultdict(list)
    mae: dict[tuple[str, str], list[float]] = defaultdict(list)
    for e in events:
        for horizon, o in outcomes.get(int(e["score_id"]), {}).items():
            if o["status"] == "DONE" and o["ret_entry"] is not None:
                returns[(e["tier"], horizon)].append(o["ret_entry"])
                if o["mfe"] is not None:
                    mfe[(e["tier"], horizon)].append(o["mfe"])
                if o["mae"] is not None:
                    mae[(e["tier"], horizon)].append(o["mae"])
    out += [
        "## 3. Rendement après le signal (depuis le prix au moment de l'alerte)",
        "",
        "Le niveau C (non alerté) sert de point de comparaison grossier.",
        "",
        "| Niveau | Horizon | n | moyenne | médiane | % positifs | MFE moy. | MAE moy. |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for tier in ("A", "B", "C"):
        for horizon in HORIZONS:
            s = summarize(returns.get((tier, horizon), []))
            if not s["n"]:
                continue
            m_fe = statistics.fmean(mfe[(tier, horizon)]) if mfe.get((tier, horizon)) else None
            m_ae = statistics.fmean(mae[(tier, horizon)]) if mae.get((tier, horizon)) else None
            hit = f"{s['hit'] * 100:.0f} %" if s["hit"] is not None else "n/d"
            out.append(
                f"| {tier} | {horizon} | {s['n']} | {_pct(s['mean'])} | {_pct(s['median'])} | {hit} | {_pct(m_fe)} | {_pct(m_ae)} |"
            )
    out.append("")

    # 4. Faux positifs et manqués -----------------------------------------------------------
    def ret_at(score_id: int, key: str, horizon_order=("1d", "eod")) -> float | None:  # noqa: ANN001
        for horizon in horizon_order:
            o = outcomes.get(score_id, {}).get(horizon)
            if o is not None and o["status"] == "DONE" and o[key] is not None:
                return o[key]
        return None

    alerted = [e for e in events if e["tier"] in ("A", "B")]
    measured = [(e, ret_at(int(e["score_id"]), "ret_entry")) for e in alerted]
    measured = [(e, r) for e, r in measured if r is not None]
    false_pos = [(e, r) for e, r in measured if r < fp_threshold]
    out += ["## 4. Faux positifs (niveaux A/B dont le rendement à 1 j < " f"{fp_threshold * 100:.0f} %)", ""]
    if measured:
        out.append(f"Taux : {len(false_pos)}/{len(measured)} = {len(false_pos) / len(measured) * 100:.0f} %")
        for e, r in sorted(false_pos, key=lambda x: x[1])[:10]:
            out.append(f"- [{e['tier']}] {e['symbol']} {_pct(r)} — {e['title'][:90]}")
    else:
        out.append("Pas encore de résultats mesurés.")
    out.append("")

    near_misses = [(e, ret_at(int(e["score_id"]), "ret_ref")) for e in events if e["tier"] == "C"]
    missed = sorted(((e, r) for e, r in near_misses if r is not None and r >= missed_threshold), key=lambda x: -x[1])
    out += [f"## 5. Opportunités manquées (niveau C ayant pris ≥ {missed_threshold * 100:.0f} % depuis le cours pré-annonce)", ""]
    if missed:
        for e, r in missed[:15]:
            out.append(f"- {e['symbol']} {_pct(r)} — {e['event_type']} — {e['title'][:90]}")
    else:
        out.append("Aucune (ou pas encore de résultats mesurés).")
    out += [
        "",
        "Limite : les hausses SANS communiqué capté (flux manquant) n'apparaissent pas ici ; à comparer "
        "manuellement avec la liste des plus fortes hausses du jour.",
        "",
    ]

    # 6. Par type d'événement ---------------------------------------------------------------
    by_type: dict[str, Counter] = defaultdict(Counter)
    for e in events:
        by_type[e["event_type"]][e["tier"]] += 1
    out += ["## 6. Par type d'événement", "", "| Type | A | B | C |", "|---|---|---|---|"]
    for event_type, counts in sorted(by_type.items()):
        out.append(f"| {event_type} | {counts['A']} | {counts['B']} | {counts['C']} |")
    out.append("")
    return "\n".join(out)
