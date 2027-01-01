"""Messages Discord du radar d'événements à venir."""

from __future__ import annotations

from datetime import date
from urllib.parse import urlsplit

from catalyst.analyst.event_judge import EventVerdict
from catalyst.events.extract import EventKind
from catalyst.events.history import ContractHistory
from catalyst.models import MarketData
from catalyst.notify.discord import _field, _fit_embed, _trim
from catalyst.notify.format import fmt_money, fmt_pct, fmt_price, fr_number, source_label
from catalyst.quant.trend import Trend
from catalyst.verify import Verification

KIND_LABELS = {
    "CONTRACT": "Contrat ou subvention à signer / attribuer",
    "REGULATORY": "Décision réglementaire",
    "VOTE": "Vote",
    "HEARING": "Audience ou réunion publique",
    "DEADLINE": "Date limite",
    "CLOSING": "Clôture ou lancement prévu",
    "EARNINGS": "Résultats financiers",
    "CONFERENCE": "Conférence",
}
# (si ça se passe bien, si ça se passe mal)
SCENARIOS = {
    "CONTRACT": ("signature annoncée, surtout avec un montant ferme", "report, conditions changées ou silence après la date"),
    "REGULATORY": ("approbation sans restriction", "refus, report ou demande de données : chute souvent brutale, avec un écart à l'ouverture"),
    "VOTE": ("approbation (souvent déjà attendue, donc petit effet)", "rejet ou report : la surprise est du côté négatif"),
    "HEARING": ("avis favorable ou dossier qui avance", "opposition, report ou nouvelles conditions"),
    "DEADLINE": ("condition remplie ou délai prolongé avant la date", "date dépassée sans accord : l'autre partie peut se retirer"),
}
_DAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
_MONTHS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"]
_ICONS = {"HAUSSIÈRE": "📈", "BAISSIÈRE": "📉", "INDÉCISE": "➡️", "INCONNUE": "❔"}


def fmt_day(d: date) -> str:
    return f"{_DAYS[d.weekday()]} {d.day}{'er' if d.day == 1 else ''} {_MONTHS[d.month - 1]} {d.year}"


def _when(days: int) -> str:
    return {0: "aujourd'hui", 1: "demain"}.get(days, f"dans {days} jours")


def _trend_lines(t: Trend, md: MarketData) -> list[str]:
    if t.label == "INCONNUE":
        return ["❔ Cours indisponibles ou historique trop court : tendance non calculée."]
    lines = [
        f"{_ICONS[t.label]} **{t.label}** · {fmt_price(t.last)} {md.quote_currency or ''}".rstrip(),
        f"5 séances {fmt_pct(t.ret_5d)} · 20 séances {fmt_pct(t.ret_20d)} · vs moyenne 50 j {fmt_pct(t.vs_sma50)}",
        f"Mouvement quotidien normal ± {fmt_pct(t.daily_move, signed=False)} · sous le plus haut d'un an : {fmt_pct(t.from_high)}",
    ]
    if t.volume_ratio is not None:
        lines.append(f"Volume des 5 dernières séances : ×{fr_number(t.volume_ratio, 1)} la normale")
    return lines + [f"⚠ {n}" for n in t.notes]


def _ai_lines(ai: EventVerdict) -> list[str]:
    sense = {"hausse": "plutôt à la hausse si ça se réalise", "baisse": "plutôt à la baisse si ça se réalise", "incertain": "sens incertain"}[ai.sens]
    return [f"Importance **{ai.importance}**, {sense}", f"Avec : {_trim(ai.contrepartie, 120)}", _trim(ai.raison, 500)]


def _history_lines(h: ContractHistory, trend: Trend) -> list[str]:
    if not h.contracts:
        return ["Aucune annonce de contrat trouvée dans la presse depuis un an."]
    lines = []
    if h.measured:
        normal = f" (un jour normal : ± {fmt_pct(trend.daily_move, signed=False)})" if trend.daily_move else ""
        lines.append(f"**{h.measured} annonce(s)** : hausse {h.ups} fois sur {h.measured}, réaction médiane {fmt_pct(h.median_reaction)}{normal}")
    for c in h.contracts[:4]:
        d = date.fromisoformat(c.day)
        move = fmt_pct(c.reaction) if c.reaction is not None else "réaction pas encore mesurable"
        then = f", puis {fmt_pct(c.after_5d)} en 5 séances" if c.after_5d is not None else ""
        lines.append(f"· {d.day} {_MONTHS[d.month - 1]} : {move}{then} — {_trim(c.title, 85)}")
    return lines


def build_event_message(
    event: dict, days_left: int, trend: Trend, md: MarketData, *, reminder: bool, history: ContractHistory | None = None,
    ai: EventVerdict | None = None, check: Verification | None = None,
) -> list[dict]:
    kind, day, symbol = event["kind"], date.fromisoformat(event["day"]), event["symbol"]
    good, bad = SCENARIOS.get(kind, SCENARIOS["DEADLINE"])
    when = f"{'au plus tard ' if event['by'] else ''}{fmt_day(day)} ({_when(days_left)})"
    name = f" · {md.long_name}" if md.long_name else ""
    cap = f"\nCapitalisation {fmt_money(md.market_cap, md.quote_currency)}" if md.market_cap else ""
    if event.get("amount_usd"):
        share = f", soit {fmt_pct(event['amount_usd'] / md.market_cap, signed=False)} de la société" if md.market_cap and (md.quote_currency or "USD") == "USD" else ""
        cap += f"\nMontant cité : {fmt_money(event['amount_usd'], 'USD')}{share}"
    early = " L'annonce peut sortir à tout moment avant cette date." if event["by"] else ""
    manual = event["source"] == "config/events.yaml" and event["url"]
    source = urlsplit(event["url"]).netloc.removeprefix("www.") if manual else source_label(event["source"] or "")
    if event.get("published"):
        said = date.fromisoformat(event["published"][:10])
        source += f", {said.day} {_MONTHS[said.month - 1]}"
        age = (day - said).days - days_left
        if age > 30:
            source += f" · ⚠ annoncé il y a {age} jours, vérifier que rien n'est déjà sorti depuis"
    label, _, warning = source.partition(" · ")
    link = (f"[{label}]({event['url']})" if event["url"] else label) + (f"\n{warning}" if warning else "")
    embed = {
        "title": _trim(f"{'⏰ RAPPEL' if reminder else '📅 À VENIR'} — {symbol}{name}", 256),
        "description": _trim(f"**{KIND_LABELS.get(kind, kind)}**\n🗓 **{when}**{cap}" + (f"\n{check.line()}" if check else ""), 4096),
        "color": 0x3498DB,
        "fields": [
            _field("La nouvelle", [f"**{_trim(event['title'], 200)}**", f"« {_trim(event['quote'], 550)} »" if event["quote"] else "", f"Source : {link}"]),
            _field("Tendance du titre", _trend_lines(trend, md)),
            *([_field("🤖 Avis de l'IA (contrat sans montant)", _ai_lines(ai))] if ai else []),
            *([_field("Ses contrats passés et l'action", _history_lines(history, trend))] if history is not None else []),
            _field("Les deux scénarios", [f"🟢 Hausse si : {good}", f"🔴 Baisse si : {bad}"]),
            _field("Trader ou éviter ?", [
                f"Pour éviter : ne pas avoir de position ouverte à cette date.{early}",
                "Pour trader : petite taille ; un stop ne protège pas d'un saut de prix entre deux séances.",
            ]),
        ],
        "footer": {"text": "Le bot connaît la date et la tendance, pas le résultat · pas un conseil financier"},
    }  # fmt: skip
    if event["url"]:
        embed["url"] = event["url"]
    return [{"embeds": [_fit_embed(embed)], "allowed_mentions": {"parse": []}}]


def build_agenda_message(rows: list[dict], today: date, watchlist: set[str]) -> list[dict]:
    lines = ["🗓 **Événements majeurs des 14 prochains jours**"]
    shown = sorted(rows, key=lambda r: (r["symbol"] not in watchlist, r["day"]))[:15]
    for r in sorted(shown, key=lambda r: r["day"]):
        d = date.fromisoformat(r["day"])
        star = "⭐ " if r["symbol"] in watchlist else ""
        kind = KIND_LABELS.get(EventKind(r["kind"]).value, r["kind"])
        lines.append(f"· {'≤ ' if r['by'] else ''}{_DAYS[d.weekday()][:3]}. {d.day} {_MONTHS[d.month - 1]} — {star}**{r['symbol']}** : {kind} — {_trim(r['title'], 70)}")
    if len(rows) > len(shown):
        lines.append(f"… et {len(rows) - len(shown)} autres (`catalyst events`)")
    return [{"content": _trim("\n".join(lines), 2000), "allowed_mentions": {"parse": []}}]
