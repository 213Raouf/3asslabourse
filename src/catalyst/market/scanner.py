"""Scanner de marché : les actions qui bougent FORT maintenant, croisées avec les nouvelles déjà lues par le bot.

Pourquoi ce module : une nouvelle seule ne dit pas si le marché s'en soucie, un mouvement seul ne dit pas pourquoi.
Les deux ensemble forment le signal le mieux documenté accessible à un particulier :
- Chan (2003, Journal of Financial Economics) : après une NOUVELLE publique, le mouvement tend à se prolonger (dérive) ;
  un mouvement extrême SANS nouvelle tend au contraire à se retourner. Effet surtout sur les petites capitalisations.
- Jiang et Zhu (2017, Journal of Financial Economics) : après un saut de cours (surtout d'une séance à l'autre), le titre
  continue en moyenne dans le même sens pendant 1 à 3 mois (attention limitée des investisseurs).
C'est une tendance statistique, pas une certitude : les alertes du scanner sont de niveau B, profil « probable ».

Le 27/11/2026, sur 77 actions échangeables (≥ 1 M$ échangés) en hausse d'au moins 8 %, le bot n'avait lu une nouvelle que
pour 2 d'entre elles : sans ce scanner, il ne voyait ni les mouvements de secteur, ni les sociétés absentes de ses fils.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime

from catalyst.textutil import fold

log = logging.getLogger(__name__)

# Bourses citées dans les communiqués, par marché du titre qui bouge (évite de confondre deux sociétés au même sigle).
_US_EXCH = r"(?:NASDAQ(?:\s*(?:GS|GM|CM|Global\s+Select|Global\s+Market|Capital\s+Market))?|NYSE(?:\s+American|\s+Arca|\s+MKT)?|OTC(?:QX|QB|\s+Pink|\s+Markets)?|Nasdaq)"
_CA_EXCH = r"(?:TSX[\s.\-]?V(?:enture)?(?:\s+Exchange)?|TSX|CSE|NEO|Cboe\s+Canada|CBOE\s*CA|Bourse\s+de\s+croissance\s+TSX|Bourse\s+de\s+Toronto)"


@dataclass
class Mover:
    symbol: str  # symbole Yahoo (ex. « ECX », « SCD.V »)
    name: str
    region: str  # « us » ou « ca »
    change_pct: float  # en %, ex. 12.5
    price: float
    volume: float
    avg_volume: float | None = None  # moyenne 3 mois (séance entière)
    market_cap: float | None = None
    currency: str | None = None
    exchange: str | None = None

    @property
    def dollar_volume(self) -> float:
        return self.volume * self.price

    @property
    def rvol(self) -> float | None:
        """Volume du jour ÷ volume moyen d'une séance ENTIÈRE (minorant du vrai RVOL en cours de séance)."""
        if not self.avg_volume:
            return None
        return self.volume / self.avg_volume

    @property
    def base_ticker(self) -> str:
        """« HPS-A.TO » -> « HPS.A », « BRK-B » -> « BRK.B » : le sigle tel qu'écrit dans un communiqué."""
        sym = self.symbol
        for suffix in (".TO", ".V", ".CN", ".NE"):
            if sym.upper().endswith(suffix):
                sym = sym[: -len(suffix)]
                break
        return sym.replace("-", ".").upper()


@dataclass
class ScannerThresholds:
    min_change_pct: float = 8.0
    min_rvol: float = 2.5
    min_price: float = 1.0
    min_dollar_volume: float = 2_000_000
    min_market_cap: float = 50_000_000


@dataclass
class ScanResult:
    movers: list[Mover] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _num(value) -> float | None:  # noqa: ANN001
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # NaN


def quote_to_mover(q: dict, region: str) -> Mover | None:
    symbol = q.get("symbol")
    change = _num(q.get("regularMarketChangePercent"))
    price = _num(q.get("regularMarketPrice"))
    volume = _num(q.get("regularMarketVolume"))
    if not symbol or change is None or price is None or volume is None:
        return None
    return Mover(
        symbol=symbol,
        name=q.get("shortName") or q.get("longName") or symbol,
        region=region,
        change_pct=change,
        price=price,
        volume=volume,
        avg_volume=_num(q.get("averageDailyVolume3Month")) or _num(q.get("averageDailyVolume10Day")),
        market_cap=_num(q.get("marketCap")),
        currency=q.get("currency"),
        exchange=q.get("fullExchangeName") or q.get("exchange"),
    )


def passes(m: Mover, th: ScannerThresholds) -> bool:
    if m.change_pct < th.min_change_pct or m.price < th.min_price or m.dollar_volume < th.min_dollar_volume:
        return False
    if m.market_cap is not None and m.market_cap < th.min_market_cap:
        return False
    return m.rvol is None or m.rvol >= th.min_rvol


def fetch_movers(region: str, th: ScannerThresholds, size: int = 100) -> ScanResult:
    """Plus fortes hausses du jour (screener Yahoo, non officiel). Appel bloquant : à lancer dans un thread."""
    import yfinance as yf
    from yfinance import EquityQuery

    result = ScanResult()
    query = EquityQuery(
        "and",
        [
            EquityQuery("eq", ["region", region]),
            EquityQuery("gt", ["percentchange", th.min_change_pct]),
            EquityQuery("gt", ["intradaymarketcap", th.min_market_cap]),
            EquityQuery("gt", ["dayvolume", 50_000]),
        ],
    )
    try:
        data = yf.screen(query, sortField="percentchange", sortAsc=False, size=size)
    except Exception as exc:  # screener non officiel : ne doit jamais casser la boucle
        result.errors.append(repr(exc))
        return result
    for q in (data or {}).get("quotes", []):
        m = quote_to_mover(q, region)
        if m is not None and passes(m, th):
            result.movers.append(m)
    return result


def ticker_pattern(mover: Mover) -> re.Pattern[str]:
    """« (NASDAQ: ECX) », « TSXV:SCD », « Cboe Canada: BTQ »… selon le marché du titre qui bouge."""
    exch = _CA_EXCH if mover.region == "ca" else _US_EXCH
    return re.compile(r"(?i:" + exch + r")\s*[:：]\s*" + re.escape(mover.base_ticker) + r"(?![A-Za-z0-9])")


_SPAM_HINTS = ("exclude:",)  # nouvelles écartées comme bruit (cabinets d'avocats, rappels d'actions collectives…)


def match_news(rows: list[dict], mover: Mover, catalysts_by_news: dict[int, str]) -> dict | None:
    """Nouvelle la plus pertinente parmi `rows` (dicts : id, title, summary, body, status, keyword_hits, t_published).

    Priorité : nouvelle déjà notée par le bot (son ticker extrait = ce titre), puis ticker trouvé dans le texte.
    Le bruit connu (spam des cabinets d'avocats) ne compte pas comme une explication.
    """
    pattern = ticker_pattern(mover)
    best: tuple[int, dict] | None = None
    for row in rows:
        hits = row.get("keyword_hits") or ""
        if any(h in hits for h in _SPAM_HINTS):
            continue
        rank = None
        if catalysts_by_news.get(int(row["id"])) == mover.symbol:
            rank = 0
        else:
            text = f"{row.get('title') or ''}\n{(row.get('summary') or '')[:2000]}\n{(row.get('body') or '')[:6000]}"
            if pattern.search(text):
                rank = 1
        if rank is None:
            continue
        if best is None or rank < best[0]:
            best = (rank, row)
    return best[1] if best else None


def name_matches(mover: Mover, title: str) -> bool:
    """Contrôle léger : un mot significatif du nom Yahoo apparaît-il dans le titre ? (signalé, pas bloquant)."""
    words = [w for w in re.split(r"[^a-z0-9]+", fold(mover.name)) if len(w) >= 4 and w not in {"corp", "holdings", "group", "inc", "limited", "company", "technologies", "resources", "therapeutics"}]
    folded = fold(title)
    return any(w in folded for w in words[:3])


def since_previous_close(now: datetime, hours: float = 20.0) -> datetime:
    """Fenêtre des nouvelles qui peuvent expliquer le mouvement du jour (depuis la veille au soir)."""
    from datetime import timedelta

    return now - timedelta(hours=hours)
