"""Chronomètre : combien de temps prend chaque étape, et les trades rapides rapportent-ils plus ?"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from sqlite3 import Row
from statistics import fmean, median, quantiles

from rapidfuzz import fuzz

from catalyst.demo.store import TradeStore
from catalyst.store.db import Database
from catalyst.textutil import normalize_title
from catalyst.timeutil import iso, parse_iso

MIN_TRADES = 30
WINDOW = timedelta(hours=2)
SAME_STORY = 60  # Benzinga réécrit les titres : seuil bas, mais la société doit être la même
BANDS = ((60, "moins de 1 min"), (180, "1 à 3 min"), (600, "3 à 10 min"), (float("inf"), "plus de 10 min"))


def _duration(seconds: float) -> str:
    return f"{seconds:.1f} s" if seconds < 10 else f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min"


def _gap(start: str | None, end: str | None) -> float | None:
    return (parse_iso(end) - parse_iso(start)).total_seconds() if start and end else None


def _line(name: str, gaps: list[float | None]) -> str:
    values = [g for g in gaps if g is not None and g >= 0]
    if not values:
        return f"| {name} | 0 | – | – |"
    slow = quantiles(values, n=10, method="inclusive")[-1] if len(values) > 1 else values[0]
    return f"| {name} | {len(values)} | {_duration(median(values))} | {_duration(slow)} |"


def _stages(title: str, rows: list[Row], validated: Callable[[Row], str | None]) -> list[str]:
    return [
        f"## {title}", "", "| Étape | Nouvelles | Médiane | 9 fois sur 10, moins de |", "|---|---|---|---|",
        _line("Parution → lue par le bot", [_gap(r["t_published"], r["t_seen"]) for r in rows]),
        _line("Lue → notée (texte, cours, règles)", [_gap(r["t_seen"], r["scored"]) for r in rows]),
        _line("Notée → validée (IA)", [_gap(r["scored"], validated(r)) for r in rows]),
        _line("Validée → alerte reçue", [_gap(validated(r), r["alerted"]) for r in rows]),
        _line("**Lue → alerte reçue**", [_gap(r["t_seen"], r["alerted"]) for r in rows]), "",
    ]  # fmt: skip


def benzinga_lead(db: Database, since: datetime | None = None) -> list[str]:
    """Même société, à deux heures près, et titres proches : combien de temps avant nos flux Benzinga a-t-il parlé de la nouvelle ?"""
    total = db.query("SELECT COUNT(DISTINCT id) n FROM headlines WHERE t_seen >= ?", (iso(since) or "",))[0]["n"]
    if not total:
        return []
    started = db.query("SELECT MIN(t_seen) t FROM headlines")[0]["t"]  # avant la première connexion, rien à comparer
    news = db.query(
        "SELECT DISTINCT n.id, n.title, n.t_seen, c.symbol FROM news n JOIN catalysts c ON c.news_id = n.id "
        "WHERE n.status != 'DUPLICATE' AND n.t_seen >= ? AND n.t_seen >= ?",
        (iso(since) or "", started),
    )
    leads = []
    for n in news:
        seen = parse_iso(n["t_seen"])
        near = db.query(
            "SELECT title, t_seen FROM headlines WHERE symbol = ? AND t_seen BETWEEN ? AND ? ORDER BY t_seen",
            ((n["symbol"] or "").replace("-", "."), iso(seen - WINDOW), iso(seen + WINDOW)),
        )
        same = next((h for h in near if fuzz.token_set_ratio(normalize_title(h["title"]), normalize_title(n["title"])) >= SAME_STORY), None)
        if same is not None:
            leads.append((seen - parse_iso(same["t_seen"])).total_seconds())
    out = ["## Benzinga en direct, face à nos flux officiels", "", f"{total} titres reçus. {len(leads)} nouvelles sur {len(news)} vues des deux côtés."]
    if leads:
        middle = median(leads)
        out.append(
            f"Benzinga premier {sum(x > 0 for x in leads)} fois sur {len(leads)}. Écart médian : {_duration(abs(middle))} "
            f"{'plus tôt' if middle >= 0 else 'plus tard'} que nos flux."
        )
    return [*out, ""]


def speed_report(db: Database, trades_path: str, since: datetime | None = None) -> str:
    lead = benzinga_lead(db, since)
    rows = db.query(
        "SELECT n.id, n.t_published, n.t_seen, s.at scored, v.at validated, f.at fast, a.at alerted FROM timings a JOIN news n ON n.id = a.news_id "
        "LEFT JOIN timings s ON s.news_id = n.id AND s.stage = 'NOTEE' LEFT JOIN timings v ON v.news_id = n.id AND v.stage = 'VALIDEE' "
        "LEFT JOIN timings f ON f.news_id = n.id AND f.stage = 'VALIDEE_RAPIDE' WHERE a.stage = 'ALERTEE' AND n.t_seen >= ?",
        (iso(since) or "",),
    )
    if not rows:
        return "\n".join(lead).rstrip() if lead else "Aucune alerte chronométrée pour l'instant : laisser tourner `catalyst run`."
    fast, normal = [r for r in rows if r["fast"]], [r for r in rows if not r["fast"]]
    out = ["# Vitesse du bot", "", *lead]
    if fast:
        out += _stages("Voie rapide (en séance)", fast, lambda r: r["fast"])
    if normal:
        out += _stages("Voie normale", normal, lambda r: r["validated"])
    if not Path(trades_path).exists():
        return "\n".join(out).rstrip()

    store = TradeStore(trades_path)
    # `race_from` = heure de lecture d'une nouvelle tradable tout de suite ; hors séance, le délai ne veut rien dire
    trades = store.query("SELECT * FROM trades WHERE race_from IS NOT NULL AND race_from >= ?", (iso(since) or "",))
    store.close()
    sent = [t for t in trades if t["submitted_at"]]
    out += ["## Trades démo en séance", "", "| Étape | Trades | Médiane | 9 fois sur 10, moins de |", "|---|---|---|---|",
            _line("Alerte → ordre envoyé", [_gap(t["t_alert"], t["submitted_at"]) for t in sent]),
            _line("**Lue → ordre envoyé**", [_gap(t["race_from"], t["submitted_at"]) for t in sent]), ""]  # fmt: skip
    dropped = [t["note"] for t in trades if t["status"] == "ECARTE"]
    for reason in ("décision trop lente", "prix parti pendant la décision", "prix déjà trop loin depuis la nouvelle"):
        if n := dropped.count(reason):
            out.append(f"- {n} trade{'s' if n > 1 else ''} annulé{'s' if n > 1 else ''} : {reason}")
    closed = [t for t in sent if t["status"] == "FERME" and t["exit_reason"] != "PARTIEL"]
    if closed:
        out += ["", "## Plus rapide, plus rentable ?", "", "| Lue → ordre | Trades | Gagnants | Moyenne |", "|---|---|---|---|"]
        lower = 0.0
        for upper, label in BANDS:
            band = [t for t in closed if lower <= _gap(t["race_from"], t["submitted_at"]) < upper]
            lower = upper
            if band:
                wins = sum(t["pnl_usd"] > 0 for t in band) / len(band)
                out.append(f"| {label} | {len(band)} | {wins * 100:.0f} % | {fmean(t['pnl_pct'] for t in band) * 100:+.1f} % |")
        if len(closed) < MIN_TRADES:
            out += ["", f"⚠️ Moins de {MIN_TRADES} trades fermés : trop peu pour conclure."]
    return "\n".join(out).rstrip()
