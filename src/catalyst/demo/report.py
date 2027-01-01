"""Résultats des trades démo : quelles nouvelles ont vraiment rapporté ?"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from sqlite3 import Row
from statistics import fmean

from catalyst.demo.store import BotReader, TradeStore

MIN_TRADES = 30
EXIT_LABELS = {"OBJECTIF": "objectif atteint", "STOP": "stop touché", "DUREE": "durée écoulée", "SANS_STOP": "stop annulé hors du bot"}


def _pct(value: float) -> str:
    return f"{value * 100:+.1f} %"


def _band(row: Row) -> str:
    return "70 à 100" if row["quality"] >= 70 else "40 à 69" if row["quality"] >= 40 else "0 à 39"


def _table(title: str, rows: list[Row], key: Callable[[Row], str]) -> list[str]:
    groups: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        groups[key(row)].append(row)
    out = [f"## {title}", "", "| Groupe | Trades | Gagnants | Moyenne | Total |", "|---|---|---|---|---|"]
    for name, trades in sorted(groups.items()):
        wins = sum(t["pnl_usd"] > 0 for t in trades) / len(trades)
        out.append(f"| {name} | {len(trades)} | {wins * 100:.0f} % | {_pct(fmean(t['pnl_pct'] for t in trades))} | {sum(t['pnl_usd'] for t in trades):+,.0f} $ |")
    return [*out, ""]


def demo_report(path: str, bot_database: str) -> str:
    if not Path(path).exists():
        return "Aucun trade démo pour l'instant : le bloc n'a pas encore tourné (voir `catalyst demo check`)."
    store = TradeStore(path)
    rows = store.query("SELECT * FROM trades ORDER BY id")
    store.close()
    # Une entrée exécutée en partie puis refermée aussitôt ne dit rien de la nouvelle
    closed = [r for r in rows if r["status"] == "FERME" and r["exit_reason"] != "PARTIEL"]
    count = Counter(r["status"] for r in rows)
    out = [
        "# Trades démo (argent fictif)", "",
        f"{len(rows)} nouvelles alertées · {len(closed)} trades fermés · {count['OUVERT'] + count['SORTIE'] + count['ENVOI']} en cours · "
        f"{count['ATTENTE']} en attente · {count['PASSE']} passées par l'agent", "",
    ]  # fmt: skip
    if closed:
        if len(closed) < MIN_TRADES:
            out += [f"⚠️ Moins de {MIN_TRADES} trades fermés : trop peu pour conclure.", ""]
        out += _table("Ensemble", closed, lambda r: "Tous")
        out += _table("Par note de qualité de l'agent", closed, _band)
        out += _table("Par niveau d'alerte du bot", closed, lambda r: r["tier"] or "?")
        out += _table("Par type de nouvelle", closed, lambda r: r["event_type"] or "?")
        out += _table("Par sens", closed, lambda r: "Achat" if r["action"] == "ACHETER" else "Vente à découvert")

    passed = [r for r in rows if r["status"] == "PASSE" and r["score_id"]]
    if passed and Path(bot_database).exists():
        bot = BotReader(bot_database)
        moves = [m for r in passed if (m := bot.outcome(r["score_id"], "1d")) is not None]
        bot.close()
        if moves:
            out += ["## Nouvelles passées par l'agent", "", f"{len(moves)} mesurées : {_pct(fmean(moves))} en moyenne une séance après l'alerte, "
                    f"{sum(abs(m) >= 0.05 for m in moves)} ont bougé d'au moins 5 %.", ""]  # fmt: skip

    lost = [r for r in rows if r["status"] in ("ECARTE", "REFUSE", "NON_EXECUTE", "PERDU")]
    if lost:
        out += ["## Nouvelles non tradées", "", *(f"- {n} × {note}" for note, n in Counter(r["note"] for r in lost).most_common()), ""]
    if closed:
        out += ["## Derniers trades", ""]
        for r in reversed(closed[-20:]):
            out.append(f"- **{r['symbol']}** {_pct(r['pnl_pct'])} ({r['pnl_usd']:+,.0f} $), {EXIT_LABELS.get(r['exit_reason'], r['exit_reason'])}, "
                       f"qualité {r['quality']}/100 : {r['title'][:90]}")  # fmt: skip
    return "\n".join(out).rstrip()
