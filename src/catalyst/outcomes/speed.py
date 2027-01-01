"""Chronomètre : combien de temps prend chaque étape, et les trades rapides rapportent-ils plus ?"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from sqlite3 import Row
from statistics import fmean, median, quantiles

from catalyst.demo.store import TradeStore
from catalyst.store.db import Database
from catalyst.timeutil import iso, parse_iso

MIN_TRADES = 30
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


def speed_report(db: Database, trades_path: str, since: datetime | None = None) -> str:
    rows = db.query(
        "SELECT n.id, n.t_published, n.t_seen, s.at scored, v.at validated, f.at fast, a.at alerted FROM timings a JOIN news n ON n.id = a.news_id "
        "LEFT JOIN timings s ON s.news_id = n.id AND s.stage = 'NOTEE' LEFT JOIN timings v ON v.news_id = n.id AND v.stage = 'VALIDEE' "
        "LEFT JOIN timings f ON f.news_id = n.id AND f.stage = 'VALIDEE_RAPIDE' WHERE a.stage = 'ALERTEE' AND n.t_seen >= ?",
        (iso(since) or "",),
    )
    if not rows:
        return "Aucune alerte chronométrée pour l'instant : laisser tourner `catalyst run`."
    fast, normal = [r for r in rows if r["fast"]], [r for r in rows if not r["fast"]]
    out = ["# Vitesse du bot", ""]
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
