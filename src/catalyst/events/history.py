"""Contrats passés d'une société (titres de Google Actualités, un an) et réaction de l'action à chacun.

Pourquoi pas les 8-K : une société n'y dépose qu'une petite partie de ses contrats (essai du 31/12/2026 : 1 retrouvé pour
BlackSky, contre une dizaine dans la presse), et les sociétés canadiennes n'en déposent pas.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from statistics import median

import feedparser
import httpx

from catalyst.models import Bar
from catalyst.textutil import fold, normalize_company, normalize_ws
from catalyst.timeutil import UTC, et_date

NEWS_URL = "https://news.google.com/rss/search"
_WORDS = "(contract OR agreement OR award OR awarded OR order OR orders OR selected OR partnership OR lease)"
_DEAL = r"(?:contracts?|agreements?|deals?|awards?|orders?|leases?|partnerships?|collaborations?|letters? of intent|task orders?|tenants?|supply|grants?)"
_ANNOUNCE_RE = re.compile(
    rf"\b(?:wins?|won|awarded|secures?|signs?|signed|inks?|lands?|receives?|announces?|agrees?|enters?|selects?|expands?|extends?|books?|gets?)\b.{{0,120}}\b{_DEAL}\b|"
    r"\b(?:selected|chosen|tapped) (?:by|for|as|to)\b|\bpartners? with\b|\b(?:selects?|awarded)\b"
)
# Financement, fusion, dirigeants, résultats, commentaires de bourse : ce ne sont pas des annonces de contrats
_OTHER_RE = re.compile(
    r"underwrit|offering|private placement|securities purchase|credit (?:agreement|facility|support)|\bloan|convertible|\bnotes?\b|at.the.market|"
    r"merger|to acquire|acquires|acquisition|\bbuyout|employment|separation|officer|\bceo\b|\bcfo\b|director|results|earnings|quarter|class action|"
    r"lawsuit|investors?\b|shares?\b|stocks?\b|valuation|price target|analyst|why |what |how |\?|inducement|settle"
)
CLUSTER_DAYS = 4  # la même annonce est reprise pendant quelques jours


@dataclass
class PastContract:
    day: str  # date de l'annonce (ISO)
    title: str
    url: str
    reaction: float | None = None  # de la clôture de la veille à celle du lendemain
    after_5d: float | None = None  # les 5 séances suivantes


@dataclass
class ContractHistory:
    contracts: list[PastContract]
    median_reaction: float | None = None
    median_size: float | None = None  # taille médiane du mouvement, quel que soit le sens
    ups: int = 0
    measured: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


def short_name(long_name: str | None) -> str | None:
    """« BlackSky Technology Inc. » → « blacksky » : les titres de presse raccourcissent le nom."""
    words = [w for w in normalize_company(long_name or "").split() if w not in {"technology", "technologies", "pharmaceuticals", "therapeutics", "systems"}]
    return " ".join(words[: 1 if words and len(words[0]) >= 5 else 2]) or None


def is_contract_news(title: str, name: str) -> bool:
    """Le titre commence par la société (pas un article qui la cite) et annonce un contrat."""
    folded = fold(title)
    at = re.search(rf"\b{re.escape(name)}\b", folded)
    return at is not None and at.start() <= 25 and bool(_ANNOUNCE_RE.search(folded[at.end() :])) and not _OTHER_RE.search(folded)


def parse_news(content: bytes | str, name: str) -> list[PastContract]:
    """Une seule entrée par annonce : la plus ancienne de chaque groupe de dates proches. Du plus récent au plus ancien."""
    found: list[tuple[date, str, str]] = []
    for e in feedparser.parse(content).entries:
        if not e.get("published_parsed"):
            continue
        title = re.sub(r"\s+-\s+[^-]{2,60}$", "", normalize_ws(e.get("title") or ""))  # « … - Business Wire »
        if is_contract_news(title, name):
            found.append((et_date(datetime(*e["published_parsed"][:6], tzinfo=UTC)), title, e.get("link") or ""))
    kept: list[PastContract] = []
    last: date | None = None
    for day, title, url in sorted(found):
        if last is None or day - last > timedelta(days=CLUSTER_DAYS):
            kept.append(PastContract(day.isoformat(), title, url))
            last = day
    return kept[::-1]


async def fetch_contracts(http: httpx.AsyncClient, ticker: str, name: str) -> list[PastContract]:
    query = f'"{name}" {ticker} {_WORDS} when:1y'
    resp = await http.get(NEWS_URL, params={"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"}, follow_redirects=True)
    resp.raise_for_status()
    return parse_news(resp.content, name)


def measure(contract: PastContract, bars: list[Bar]) -> None:
    """De la veille au lendemain : on ignore si l'annonce est sortie avant ou après la séance."""
    day = date.fromisoformat(contract.day)
    days = [et_date(b.t) for b in bars]
    before = [i for i, d in enumerate(days) if d < day]
    after = [i for i, d in enumerate(days) if d > day]
    if not before or not after or bars[before[-1]].c <= 0:
        return
    end = after[0]
    contract.reaction = bars[end].c / bars[before[-1]].c - 1
    if end + 5 < len(bars):
        contract.after_5d = bars[end + 5].c / bars[end].c - 1


def summarize(contracts: list[PastContract]) -> ContractHistory:
    moves = [c.reaction for c in contracts if c.reaction is not None]
    return ContractHistory(
        contracts=contracts, measured=len(moves), ups=sum(m > 0 for m in moves),
        median_reaction=median(moves) if moves else None, median_size=median(abs(m) for m in moves) if moves else None,
    )  # fmt: skip
