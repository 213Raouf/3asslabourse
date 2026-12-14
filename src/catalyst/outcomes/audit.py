"""Audit des nouvelles ÉCARTÉES : qu'ont fait les cours après les nouvelles filtrées, rejetées ou notées C ?

Le suivi des résultats (tracker) ne mesure que les nouvelles notées : le bot ne voyait donc jamais ses propres
« manqués ». Ici, on mesure TOUTES les nouvelles qui citent un ticker, avec les barres journalières, et on regroupe
par type de nouvelle. C'est ce qui permet de trancher : un rejet est-il de la malchance (ce type de nouvelle ne bouge
pas en général) ou un trou systématique (ce type bouge souvent et on l'écarte à chaque fois) ?

Réaction mesurée sur la séance de réaction (celle dont la clôture suit la publication), par rapport à la clôture
précédente. C'est une mesure grossière : un mouvement de la séance peut précéder la nouvelle quand elle sort en séance.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from catalyst.extract.deterministic import choose_listing, find_listing_groups
from catalyst.models import Bar
from catalyst.store.db import Database
from catalyst.timeutil import et_date, parse_iso, session_close_dt, session_open_dt

log = logging.getLogger(__name__)

# Seuils d'un mouvement « fort » : variation de clôture, volume relatif, montant échangé ce jour-là (USD)
MOVE_MIN = 0.10
VOLUME_RATIO_MIN = 3.0
TRADED_USD_MIN = 25_000.0
CANADIAN_SUFFIXES = (".TO", ".V", ".CN", ".NE")

# Familles de nouvelles, d'après le titre (la première qui correspond l'emporte).
CATEGORIES: list[tuple[str, re.Pattern[str]]] = [
    (name, re.compile(pattern, re.I))
    for name, pattern in [
        ("Financement", r"private placement|placement|offering|financing|flow[- ]through|bought deal|warrants?|prospectus|financement"),
        ("Essai clinique", r"top-?line|primary endpoint|pivotal|phase (?:1|2|3|i|ii|iii)|clinical (?:trial|data)|trial results"),
        ("Forage / teneurs", r"drill|intersect|assay|g/t|\bgpt\b|metres|meters|% ?cu|cueq|aueq|grades?|sampling|trench|discovery|high[- ]grade|mineraliz"),
        ("Étude / ressource", r"resource estimate|mineral resource|\bpea\b|feasibility|ni 43-101|\bmre\b|preliminary economic"),
        ("Résultats financiers", r"quarter|\bq[1-4]\b|results|revenue|earnings|fiscal|ebitda"),
        ("Fusion / acquisition", r"acquir|acquisition|merger|arrangement|takeover|tender offer|business combination|definitive agreement|letter of intent|\bloi\b"),
        ("FDA / réglementaire", r"\bfda\b|\bnda\b|\bbla\b|approval|clearance|designation|pdufa"),
        ("Contrat / partenariat", r"contract|award|purchase order|\border\b|supply agreement|partnership|agreement|collaborat|selected"),
        ("Permis", r"permit|licen[cs]e|lease granted"),
        ("Direction", r"appoint|\bceo\b|\bcfo\b|director|management change|resign|chair"),
        ("Corporatif", r"name change|consolidation|split|annual general|meeting|dividend|conference|webinar|update|listing|options|grant"),
    ]
]


def category(title: str) -> str:
    for name, pattern in CATEGORIES:
        if pattern.search(title):
            return name
    return "Autre"


@dataclass
class Reaction:
    session: str  # date de la séance de réaction (AAAA-MM-JJ)
    ref: float  # clôture précédente
    r_open: float
    r_close: float
    r_high: float
    r_next: float | None  # clôture de la séance suivante, par rapport à `ref`
    volume_ratio: float | None  # volume du jour / moyenne des 20 séances précédentes
    traded_usd: float
    adv_usd: float
    in_session: bool  # publiée pendant la séance : une partie du mouvement peut précéder la nouvelle

    @property
    def strong_up(self) -> bool:
        return self.r_close >= MOVE_MIN and (self.volume_ratio or 0) >= VOLUME_RATIO_MIN and self.traded_usd >= TRADED_USD_MIN

    @property
    def strong_down(self) -> bool:
        return self.r_close <= -MOVE_MIN and (self.volume_ratio or 0) >= VOLUME_RATIO_MIN and self.traded_usd >= TRADED_USD_MIN


def reaction_from_bars(bars: list[Bar], t_published: datetime, fx_to_usd: float = 1.0) -> Reaction | None:
    """Réaction de la première séance dont la clôture suit la publication (fonction pure, testable)."""
    bars = sorted(bars, key=lambda b: b.t)
    idx = next((k for k, b in enumerate(bars) if session_close_dt(et_date(b.t)) > t_published), None)
    if idx is None or idx == 0:
        return None
    day, prev = bars[idx], bars[idx - 1]
    if not prev.c:
        return None
    window = bars[max(0, idx - 20) : idx]
    avg_volume = sum(b.v for b in window) / len(window)
    adv_usd = sum(b.v * b.c for b in window) / len(window) * fx_to_usd
    nxt = bars[idx + 1] if idx + 1 < len(bars) else None
    d = et_date(day.t)
    return Reaction(
        session=d.isoformat(),
        ref=prev.c,
        r_open=day.o / prev.c - 1,
        r_close=day.c / prev.c - 1,
        r_high=day.h / prev.c - 1,
        r_next=(nxt.c / prev.c - 1) if nxt is not None else None,
        volume_ratio=(day.v / avg_volume) if avg_volume > 0 else None,
        traded_usd=day.v * day.c * fx_to_usd,
        adv_usd=adv_usd,
        in_session=session_open_dt(d) <= t_published < session_close_dt(d),
    )


@dataclass
class AuditItem:
    news_id: int
    status: str  # FILTERED | REJECTED | SCORED
    tier: str | None
    source: str
    title: str
    symbol: str
    t_published: datetime
    reason: str | None = None  # raison principale du niveau C, ou motif du rejet
    reaction: Reaction | None = None

    @property
    def dismissed(self) -> bool:
        """Écartée par le bot : filtrée, rejetée, ou notée sans alerte (C)."""
        return self.status != "SCORED" or self.tier == "C"


def collect_items(db: Database, since: datetime, priority: list[str]) -> list[AuditItem]:
    """Nouvelles (hors doublons) qui citent un ticker. Les notées gardent le ticker validé par le pipeline."""
    rows = db.query(
        "SELECT id, source, status, title, summary, body, t_published, t_seen, error FROM news "
        "WHERE status IN ('FILTERED', 'REJECTED', 'SCORED') AND COALESCE(t_published, t_seen) >= ? ORDER BY id",
        (since.isoformat(),),
    )
    scored = {
        int(r["news_id"]): r
        for r in db.query(
            "SELECT c.news_id, c.symbol, s.tier, s.data FROM catalysts c JOIN scores s ON s.catalyst_id = c.id "
            "WHERE COALESCE(s.origin, 'live') != 'recheck' ORDER BY s.id"
        )
    }
    items: list[AuditItem] = []
    for r in rows:
        t_pub = parse_iso(r["t_published"] or r["t_seen"])
        if t_pub is None:
            continue
        symbol, tier, reason = None, None, r["error"]
        sc = scored.get(int(r["id"]))
        if sc is not None:
            symbol, tier = sc["symbol"], sc["tier"]
            reasons = json.loads(sc["data"]).get("reasons") or []
            reason = reasons[0] if reasons else None
        if symbol is None:
            text = f"{r['title']}\n{r['summary'] or ''}\n{(r['body'] or '')[:3000]}"
            groups = find_listing_groups(text)
            if groups:
                listing = choose_listing([li for li, _ in groups[0]], priority)
                symbol = listing.yahoo_symbol if listing else None
        if symbol:
            items.append(AuditItem(int(r["id"]), r["status"], tier, r["source"], r["title"], symbol, t_pub, reason))
    return items


def daily_frame_to_bars(df) -> list[Bar]:  # noqa: ANN001
    """Barres journalières d'un DataFrame yfinance.

    `yf.download` date ses barres journalières SANS fuseau (« 2026-11-24 00:00 ») : les lire comme minuit UTC les décale
    à la veille en heure de l'Est. On garde la date de la séance et on la place à minuit HE, comme le reste du code.
    """
    import math

    from catalyst.timeutil import ET, UTC

    bars: list[Bar] = []
    for ts, row in df.iterrows():
        values = [row.get(k) for k in ("Open", "High", "Low", "Close", "Volume")]
        try:
            o, h, l, c, v = (float(x) for x in values)  # noqa: E741
        except (TypeError, ValueError):
            continue
        if any(math.isnan(x) for x in (o, h, l, c)):
            continue
        day = ts.date() if ts.tzinfo is None else ts.tz_convert(ET).date()
        t = datetime.combine(day, datetime.min.time(), tzinfo=ET).astimezone(UTC)
        bars.append(Bar(t, o, h, l, c, 0.0 if math.isnan(v) else v))
    return bars


def fetch_daily_bars(symbols: list[str], start: datetime, end: datetime) -> dict[str, list[Bar]]:
    """Barres journalières Yahoo, téléchargées par lots (une requête pour ~80 tickers)."""
    import pandas as pd
    import yfinance as yf

    out: dict[str, list[Bar]] = {}
    for k in range(0, len(symbols), 80):
        chunk = symbols[k : k + 80]
        try:
            df = yf.download(chunk, start=start.date().isoformat(), end=(end + timedelta(days=1)).date().isoformat(),
                             interval="1d", group_by="ticker", auto_adjust=False, threads=True, progress=False)  # fmt: skip
        except Exception as exc:  # noqa: BLE001 — un lot raté ne doit pas faire échouer tout l'audit
            log.warning("audit : lot %d indisponible (%r)", k, exc)
            continue
        for sym in chunk:
            try:
                sub = df[sym] if isinstance(df.columns, pd.MultiIndex) else df
            except KeyError:
                continue
            bars = daily_frame_to_bars(sub.dropna(how="all"))
            if bars:
                out[sym] = bars
    return out


def _fx(symbol: str, cad_to_usd: float) -> float:
    return cad_to_usd if symbol.endswith(CANADIAN_SUFFIXES) else 1.0


def run_audit(
    db: Database,
    since: datetime,
    priority: list[str],
    cad_to_usd: float,
    now: datetime,
    fetch: Callable[[list[str], datetime, datetime], dict[str, list[Bar]]] = fetch_daily_bars,
) -> list[AuditItem]:
    items = collect_items(db, since, priority)
    bars = fetch(sorted({i.symbol for i in items}), since - timedelta(days=45), now)
    for item in items:
        if item.symbol in bars:
            item.reaction = reaction_from_bars(bars[item.symbol], item.t_published, _fx(item.symbol, cad_to_usd))
    return items


def _pct(x: float | None) -> str:
    return "n/d" if x is None else f"{x * 100:+.1f} %".replace(".", ",")


def _usd(x: float) -> str:
    if x >= 1e6:
        return f"{x / 1e6:.1f} M$".replace(".", ",")
    return f"{x / 1e3:.0f} k$"


def _status_label(item: AuditItem) -> str:
    if item.status == "SCORED":
        return f"notée {item.tier}"
    return {"FILTERED": "filtrée (mots-clés)", "REJECTED": "rejetée"}.get(item.status, item.status)


def audit_report(items: list[AuditItem], since: datetime) -> str:
    measured = [i for i in items if i.reaction is not None]
    out = [
        f"# Audit des nouvelles écartées depuis le {since.date().isoformat()}",
        "",
        f"{len(items)} nouvelles citent un ticker ; {len(measured)} ont une réaction mesurable (barres journalières Yahoo).",
        f"Mouvement fort = clôture à ±{MOVE_MIN:.0%} de la veille, volume ≥ {VOLUME_RATIO_MIN:.0f}× la moyenne 20 j, "
        f"≥ {TRADED_USD_MIN / 1e3:.0f} k$ échangés ce jour-là.",
        "",
        "## Par statut",
        "",
        "| Statut | Mesurées | Hausses fortes | Baisses fortes |",
        "|---|---|---|---|",
    ]
    groups: dict[str, list[AuditItem]] = {}
    for i in measured:
        groups.setdefault(_status_label(i), []).append(i)
    for label, group in sorted(groups.items()):
        up = sum(i.reaction.strong_up for i in group)  # type: ignore[union-attr]
        down = sum(i.reaction.strong_down for i in group)  # type: ignore[union-attr]
        out.append(f"| {label} | {len(group)} | {up} ({up / len(group):.0%}) | {down} |")

    out += [
        "",
        "## Par type de nouvelle (toutes, alertées ou non)",
        "",
        "Une famille où les hausses fortes sont rares et équilibrées par les baisses : la rejeter n'est pas un trou.",
        "",
        "| Type | Mesurées | dont écartées | Hausses fortes | dont écartées | Baisses fortes |",
        "|---|---|---|---|---|---|",
    ]
    by_cat: dict[str, list[AuditItem]] = {}
    for i in measured:
        by_cat.setdefault(category(i.title), []).append(i)
    for name, group in sorted(by_cat.items(), key=lambda kv: -len(kv[1])):
        ups = [i for i in group if i.reaction.strong_up]  # type: ignore[union-attr]
        downs = sum(i.reaction.strong_down for i in group)  # type: ignore[union-attr]
        out.append(
            f"| {name} | {len(group)} | {sum(i.dismissed for i in group)} | {len(ups)} | {sum(i.dismissed for i in ups)} | {downs} |"
        )

    def listing(title: str, rows: list[AuditItem]) -> None:
        out.extend(["", f"## {title}", ""])
        if not rows:
            out.append("Aucune.")
            return
        out.extend(["| Ticker | Séance | Ouverture | Clôture | J+1 | Volume | Échangé | ADV 20 j | Statut | Titre |", "|---|---|---|---|---|---|---|---|---|---|"])
        for i in rows:
            r = i.reaction
            assert r is not None
            seance = r.session + (" (en séance)" if r.in_session else "")
            statut = _status_label(i) + (f" — {i.reason}" if i.reason and i.status != "FILTERED" else "")
            out.append(
                f"| {i.symbol} | {seance} | {_pct(r.r_open)} | {_pct(r.r_close)} | {_pct(r.r_next)} | "
                f"{(r.volume_ratio or 0):.1f}× | {_usd(r.traded_usd)} | {_usd(r.adv_usd)} | {statut} | {i.title[:90]} |"
            )

    dismissed_up = sorted((i for i in measured if i.dismissed and i.reaction.strong_up), key=lambda i: -i.reaction.r_close)  # type: ignore[union-attr]
    dismissed_down = sorted((i for i in measured if i.dismissed and i.reaction.strong_down), key=lambda i: i.reaction.r_close)  # type: ignore[union-attr]
    alerted = [i for i in measured if i.status == "SCORED" and i.tier in ("A", "B")]
    listing("Écartées qui ont fortement MONTÉ (à examiner une par une)", dismissed_up)
    listing("Alertées (A / B)", alerted)
    listing("Écartées qui ont fortement baissé (pour mémoire)", dismissed_down)
    counts = Counter(i.status for i in items if i.reaction is None)
    out += [
        "",
        "## Limites",
        "",
        f"- Sans réaction mesurable : {dict(counts) or 0} (ticker inconnu de Yahoo, séance pas encore close, données manquantes).",
        "- Les nouvelles sans ticker dans le titre ou le résumé ne sont pas mesurées (le corps n'est lu qu'après le filtre).",
        "- Barres journalières : le mouvement d'une séance peut précéder une nouvelle publiée en séance ; les cours CSE "
        "de Yahoo sont parfois faux — vérifier un cas intéressant sur la fiche de la bourse avant de conclure.",
        "",
    ]
    return "\n".join(out)
