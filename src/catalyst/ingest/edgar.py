"""SEC EDGAR : derniers formulaires 8-K d'une société américaine (source officielle, gratuite, temps réel).

Utilisé par le scanner quand une action américaine bondit sans nouvelle dans nos fils : beaucoup de sociétés diffusent par
Business Wire ou ACCESS Newswire (non lus par le bot : leurs flux RSS publics sont vides ou mal étiquetés, vérifié le
27/11/2026), mais toute société américaine doit déposer un 8-K pour un événement important (résultats : item 2.02,
accord important : 1.01, acquisition conclue : 2.01…).

Règles d'accès de la SEC : au plus 10 requêtes par seconde et un User-Agent qui identifie l'utilisateur (nom + courriel).
Le bot utilise SEC_USER_AGENT (fichier .env) s'il est défini, sinon son User-Agent générique.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from urllib.parse import urljoin

import feedparser
import httpx

from catalyst.ingest.html import html_to_text
from catalyst.timeutil import utcnow

log = logging.getLogger(__name__)

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
COMPANY_FEED = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik:010d}&type={form}&dateb=&owner=include&count={count}&output=atom"  # count : 10, 20, 40, 80 ou 100 (sinon HTTP 400)

# Recherche plein texte de la SEC : tous les 8-K de toutes les sociétés, sans liste de titres
SEARCH_URL = "https://efts.sec.gov/LATEST/search-index"
_TICKER_IN_NAME_RE = re.compile(r"\(([A-Z][A-Z0-9.\-]{0,6})(?:,[^)]*)?\)\s+\(CIK")

_DOC_LINK_RE = re.compile(r'href="([^"]*/Archives/edgar/data/[^"]+\.html?)"', re.IGNORECASE)
_BLOCK_END_RE = re.compile(r"</(?:div|tr|h\d)>|<br\s*/?>", re.IGNORECASE)  # la SEC met tout en <div> : sans saut, les titres se collent

MATERIAL_ITEMS = frozenset({"1.01", "1.02", "2.01", "2.02", "3.01", "7.01", "8.01"})
ITEM_LABELS_FR = {
    "1.01": "accord important signé",
    "1.02": "fin d'un accord important",
    "2.01": "acquisition / cession conclue",
    "2.02": "résultats financiers",
    "2.03": "nouvelle dette",
    "3.01": "avis de radiation de la cote",
    "3.02": "émission d'actions non enregistrée",
    "5.02": "départ / nomination de dirigeants",
    "7.01": "communication publique (Reg FD)",
    "8.01": "autre événement",
}


@dataclass
class Filing:
    form: str
    filed_at: datetime | None
    items: list[str] = field(default_factory=list)
    url: str | None = None

    @property
    def material(self) -> bool:
        """Dépôt qui peut expliquer un mouvement : un 8-K avec un item important. Un 6-K (émetteur étranger) est déposé pour
        tout et n'importe quoi (rapports mensuels…) : sans le lire, ce n'est pas une explication (Banco Bradesco, 27/11)."""
        return self.form.upper().startswith("8-K") and any(i in MATERIAL_ITEMS for i in self.items)

    def label(self) -> str:
        items = ", ".join(f"{i} {ITEM_LABELS_FR.get(i, '')}".strip() for i in self.items if i != "9.01")
        return f"{self.form}" + (f" ({items})" if items else "")


@dataclass(frozen=True)
class SearchHit:
    ticker: str
    url: str
    filed: date
    label: str
    press_release: bool  # communiqué joint (EX-99) plutôt que formulaire


def parse_search(data: dict) -> list[SearchHit]:
    """Document principal et communiqués joints (EX-99) des sociétés cotées ; les contrats complets (EX-10) sont ignorés."""
    hits = []
    for h in data.get("hits", {}).get("hits", []):
        src, (adsh, _, filename) = h["_source"], h["_id"].partition(":")
        ticker = _TICKER_IN_NAME_RE.search((src.get("display_names") or [""])[0])
        kind = src.get("file_type") or ""
        if ticker is None or not (kind.startswith("8-K") or kind.startswith("EX-99")):
            continue
        url = f"https://www.sec.gov/Archives/edgar/data/{int(src['ciks'][0])}/{adsh.replace('-', '')}/{filename}"
        label = Filing(form=src.get("form") or "8-K", filed_at=None, items=src.get("items") or []).label()
        hits.append(SearchHit(ticker.group(1), url, date.fromisoformat(src["file_date"]), label, kind.startswith("EX-99")))
    return hits


def sec_user_agent(default: str) -> str:
    return os.environ.get("SEC_USER_AGENT") or default


class EdgarClient:
    def __init__(self, client: httpx.AsyncClient, user_agent: str):
        self.client = client
        self.headers = {"User-Agent": sec_user_agent(user_agent)}
        self._tickers: dict[str, int] = {}
        self._tickers_at: datetime | None = None

    async def cik_for(self, ticker: str) -> int | None:
        now = utcnow()
        if self._tickers_at is None or now - self._tickers_at > timedelta(hours=24):
            try:
                resp = await self.client.get(TICKERS_URL, headers=self.headers, follow_redirects=True)
                resp.raise_for_status()
                data = resp.json()
                self._tickers = {str(v["ticker"]).upper(): int(v["cik_str"]) for v in data.values()}
                self._tickers_at = now
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                log.warning("EDGAR : table des tickers indisponible (%r)", exc)
                return None
        return self._tickers.get(ticker.upper().replace(".", "-")) or self._tickers.get(ticker.upper())

    async def search(self, phrase: str, start: date, end: date) -> list[SearchHit] | None:
        """300 documents 8-K au plus ; None si la recherche est en panne (elle renvoie parfois une erreur 500 passagère)."""
        params = {"q": f'"{phrase}"', "forms": "8-K", "dateRange": "custom", "startdt": start.isoformat(), "enddt": end.isoformat()}
        out: list[SearchHit] = []
        for offset in (0, 100, 200):
            data = await self._search_page(phrase, params | {"from": str(offset)})
            if data is None:
                return None
            out += parse_search(data)
            if len(data["hits"]["hits"]) < 100:
                break
        return out

    async def _search_page(self, phrase: str, params: dict[str, str]) -> dict | None:
        for attempt in range(3):
            try:
                resp = await self.client.get(SEARCH_URL, params=params, headers=self.headers)
                resp.raise_for_status()
                data = resp.json()
                data["hits"]["hits"]  # noqa: B018 — KeyError si le format change
                return data
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                log.info("recherche SEC « %s » : essai %d en échec (%r)", phrase, attempt + 1, exc)
                await asyncio.sleep(1.0)
        return None

    async def _page(self, url: str) -> str:
        await asyncio.sleep(0.4)  # la SEC limite à 10 requêtes par seconde
        resp = await self.client.get(url, headers=self.headers, follow_redirects=True)
        resp.raise_for_status()
        return resp.text

    async def documents(self, index_url: str) -> list[str]:
        """Document principal et communiqués joints d'un dépôt."""
        page = (await self._page(index_url)).replace("/ix?doc=", "")
        links = dict.fromkeys(urljoin(index_url, h) for h in _DOC_LINK_RE.findall(page))
        return [u for u in links if "-index" not in u][:3]

    async def text(self, url: str) -> str:
        return html_to_text(_BLOCK_END_RE.sub(r"\g<0><p></p>", await self._page(url)))

    async def recent_filings(self, ticker: str, since: datetime, form: str = "8-K", count: int = 10) -> list[Filing]:
        cik = await self.cik_for(ticker)
        if cik is None:
            return []
        try:
            resp = await self.client.get(COMPANY_FEED.format(cik=cik, form=form, count=count), headers=self.headers, follow_redirects=True)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("EDGAR : dépôts de %s indisponibles (%r)", ticker, exc)
            return []
        return [f for f in parse_company_feed(resp.content) if f.filed_at is None or f.filed_at >= since]


_ITEM_RE = re.compile(r"\b(?:Item|Items?)\s+(\d\.\d\d)")


def parse_company_feed(content: bytes | str) -> list[Filing]:
    parsed = feedparser.parse(content)
    out: list[Filing] = []
    for e in parsed.entries:
        form = (e.get("category") or e.get("title") or "8-K").split(" ")[0]
        filed = None
        if e.get("updated_parsed"):
            from catalyst.timeutil import UTC

            filed = datetime(*e["updated_parsed"][:6], tzinfo=UTC)
        summary = e.get("summary") or ""
        items = list(dict.fromkeys(_ITEM_RE.findall(summary)))
        out.append(Filing(form=form, filed_at=filed, items=items, url=e.get("link")))
    return out
