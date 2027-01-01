"""Message Discord du soir : « À analyser », puis l'état du bot en une ou deux lignes."""

from __future__ import annotations

from datetime import datetime
from urllib.parse import quote

from catalyst.notify.discord import _MONTHS_FR, _field, _fit_embed, _trim
from catalyst.notify.format import fmt_time_et
from catalyst.outcomes.digest import DaySummary
from catalyst.outcomes.shortlist import Candidate


def _links(c: Candidate) -> str:
    links = [f"[Source]({c.url})"] if c.url else []
    links.append(f"[Graphique](https://finance.yahoo.com/quote/{quote(c.symbol)})")
    links.append(f"[Avis sur X](https://x.com/search?q=%24{quote(c.symbol.split('.')[0])}&f=live)")
    return " · ".join(links)


def _hour(dt: datetime) -> str:
    return fmt_time_et(dt).split(" à ")[-1].removesuffix(" HE")


def _bot_lines(s: DaySummary, pings: int, held: int, feeds_in_error: list[str], overflows: list[tuple[str, datetime]]) -> list[str]:
    scored = sum(s.tiers.values())
    lines = [f"{s.news_total} nouvelles lues, {scored} notées, {pings} alerte(s) en direct."]
    if held:
        lines.append(f"{held} retenue(s) : non confirmée(s), contredite(s) ou sans intérêt.")
    if s.calendar_note:
        lines.append(f"{s.calendar_note}.")
    if s.gaps:
        lines.append("⚠ Le bot était arrêté ou en veille : " + ", ".join(f"{_hour(a)} → {_hour(b)}" for a, b, _ in s.gaps[:5]) + ".")
    if feeds_in_error:
        lines.append("⚠ Sources en panne : " + ", ".join(feeds_in_error[:6]) + ".")
    if overflows:
        lines.append("⚠ Nouvelles peut-être perdues (source trop chargée) : " + ", ".join(sorted({f for f, _ in overflows})[:6]) + ".")
    return lines


def build_shortlist_message(
    picks: list[Candidate], summary: DaySummary, *, ai: bool, pings: int, held: int = 0, feeds_in_error: list[str] | None = None,
    overflows: list[tuple[str, datetime]] | None = None,
) -> list[dict]:  # fmt: skip
    day = f"{summary.day.day} {_MONTHS_FR[summary.day.month - 1]}"
    fields = [
        _field(f"{i}. {c.symbol} · {c.name}" + (" · déjà reçu en direct" if c.alerted else ""), [
            f"**{_trim(c.headline, 180)}**", f"Pourquoi : {_trim(' · '.join(c.why), 350)}", c.verified and _trim(c.verified, 300), f"À vérifier : {_trim(c.check, 250)}", _links(c),
        ])
        for i, c in enumerate(picks, 1)
    ]  # fmt: skip
    if picks:
        intro = "Du plus intéressant au moins intéressant. " + ("Choisis par l'IA parmi les nouvelles du jour." if ai else "Classés par le bot, sans avis de l'IA.")
    else:
        intro = "Rien d'assez solide aujourd'hui. Tu peux passer ton tour."
    fields.append(_field("État du bot", _bot_lines(summary, pings, held, feeds_in_error or [], overflows or [])))
    embed = {
        "title": f"📌 À analyser · {day}",
        "description": intro,
        "color": 0x9B59B6,
        "fields": fields,
        "footer": {"text": "Une piste à étudier, pas un conseil d'achat"},
    }
    return [{"embeds": [_fit_embed(embed)], "allowed_mentions": {"parse": []}}]
