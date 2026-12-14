"""SEC EDGAR : derniers formulaires 8-K d'une société américaine (source officielle, gratuite, temps réel).

Utilisé par le scanner quand une action américaine bondit sans nouvelle dans nos fils : beaucoup de sociétés diffusent par
Business Wire ou ACCESS Newswire (non lus par le bot : leurs flux RSS publics sont vides ou mal étiquetés, vérifié le
27/11/2026), mais toute société américaine doit déposer un 8-K pour un événement important (résultats : item 2.02,
accord important : 1.01, acquisition conclue : 2.01…).

Règles d'accès de la SEC : au plus 10 requêtes par seconde et un User-Agent qui identifie l'utilisateur (nom + courriel).
Le bot utilise SEC_USER_AGENT (fichier .env) s'il est défini, sinon son User-Agent générique.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import feedparser
import httpx

from catalyst.timeutil import utcnow

log = logging.getLogger(__name__)

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
COMPANY_FEED = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik:010d}&type={form}&dateb=&owner=include&count={count}&output=atom"  # count : 10, 20, 40, 80 ou 100 (sinon HTTP 400)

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
