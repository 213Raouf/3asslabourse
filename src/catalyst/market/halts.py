"""Détection des arrêts de cotation (halts) par des SOURCES DÉDIÉES, jamais déduite du prix.

- Canada : avis « CIRO Trading Halt - XXX » / « CIRO Trade Resumption - XXX » diffusés sur le fil CNW.
- États-Unis : flux RSS officiel Nasdaq Trader.
Règle : l'absence d'avis n'est pas une preuve. Sans source fiable, le statut reste UNKNOWN.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

import feedparser
import httpx

from catalyst.models import HaltInfo, HaltStatus, Listing
from catalyst.store.db import Database
from catalyst.timeutil import ET, UTC, parse_iso, utcnow

log = logging.getLogger(__name__)

_SYM = r"(?P<sym>[A-Z][A-Z0-9]{0,5}(?:\.[A-Z0-9]{1,3})?)"
_SEP = r"\s*[-–—:]\s*"
# Sur le fil CNW, l'émetteur est écrit EN TOUTES LETTRES : « Canadian Investment Regulatory Organization Trading Halt - CBI »
# (vérifié sur les 14 avis du 23 au 27/11/2026). L'ancienne regex n'acceptait que le sigle « CIRO » : aucun halt canadien
# n'avait jamais été enregistré (table halts vide), les avis finissaient « sans ticker » ou « doublons ».
_REGULATOR = (
    r"(?:CIRO|IIROC|OCRI|OCRCVM|Canadian\s+Investment\s+Regulatory\s+Organi[sz]ation|"
    r"Organisme\s+canadien\s+de\s+r[ée]glementation\s+des\s+investissements)"
)
HALT_NOTICE_RES: list[tuple[str, re.Pattern[str]]] = [
    ("RESUMED", re.compile(r"^" + _REGULATOR + r"\s*[-–]?\s*(?:Trade|Trading)\s+Resumption" + _SEP + _SYM, re.I)),
    ("RESUMED", re.compile(r"^" + _REGULATOR + r"\s*[-–]?\s*Reprise\s+(?:des\s+op[ée]rations|de\s+la\s+n[ée]gociation)" + _SEP + _SYM, re.I)),
    ("HALTED", re.compile(r"^" + _REGULATOR + r"\s*[-–]?\s*(?:Trading|Trade)\s+(?:Halt|Delay)" + _SEP + _SYM, re.I)),
    ("HALTED", re.compile(r"^" + _REGULATOR + r"\s*[-–]?\s*(?:Arr[êe]t|Suspension|Retard)\s+(?:des\s+op[ée]rations|de\s+la\s+n[ée]gociation)" + _SEP + _SYM, re.I)),
]  # fmt: skip


@dataclass
class HaltNotice:
    symbol: str
    status: str  # HALTED | RESUMED
    source: str


def parse_halt_notice(title: str) -> HaltNotice | None:
    clean = title.strip()
    for status, regex in HALT_NOTICE_RES:
        m = regex.search(clean)
        if m:
            return HaltNotice(symbol=m.group("sym").upper(), status=status, source="CIRO")
    return None


def _entry_field(entry, suffix: str) -> str:  # noqa: ANN001
    """feedparser expose <ndaq:IssueSymbol> sous une clé du type « ndaq_issuesymbol »."""
    for key, value in entry.items():
        if key.lower().endswith(suffix):
            return str(value or "").strip()
    return ""


def parse_nasdaq_halts(content: bytes | str) -> dict[str, HaltInfo]:
    """Halts en cours (sans heure de reprise) dans le flux Nasdaq Trader."""
    parsed = feedparser.parse(content)
    current: dict[str, HaltInfo] = {}
    for entry in parsed.entries:
        symbol = _entry_field(entry, "issuesymbol") or (entry.get("title") or "").strip()
        if not symbol:
            continue
        resumed = _entry_field(entry, "resumptiontradetime")
        if resumed:
            continue
        since = None
        date_s, time_s = _entry_field(entry, "haltdate"), _entry_field(entry, "halttime")
        if date_s and time_s:
            try:
                since = datetime.strptime(f"{date_s} {time_s[:8]}", "%m/%d/%Y %H:%M:%S").replace(tzinfo=ET).astimezone(UTC)
            except ValueError:
                since = None
        current[symbol.upper()] = HaltInfo(
            status=HaltStatus.HALTED, source="NASDAQ_TRADER", since=since, reason=_entry_field(entry, "reasoncode") or None
        )
    return current


class HaltRegistry:
    def __init__(self, db: Database, us_max_age_minutes: float = 10.0, ca_max_age_hours: float = 24.0):
        self.db = db
        self.us_max_age = timedelta(minutes=us_max_age_minutes)
        self.ca_max_age = timedelta(hours=ca_max_age_hours)
        self._us_halts: dict[str, HaltInfo] = {}
        self._us_fetched_at: datetime | None = None

    # --- alimentation ---
    def record_notice(self, notice: HaltNotice, at: datetime) -> None:
        self.db.upsert_halt(notice.symbol, "CA", notice.status, at, notice.source)

    def update_us(self, halts: dict[str, HaltInfo], fetched_at: datetime) -> None:
        self._us_halts = halts
        self._us_fetched_at = fetched_at

    async def refresh_us(self, client: httpx.AsyncClient, url: str) -> bool:
        try:
            resp = await client.get(url, follow_redirects=True)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("flux des halts Nasdaq indisponible : %r", exc)
            return False
        self.update_us(parse_nasdaq_halts(resp.content), utcnow())
        return True

    # --- lecture ---
    def current_us(self, now: datetime) -> dict[str, HaltInfo]:
        """Halts US en cours selon la dernière liste Nasdaq Trader (vide si la liste est trop ancienne)."""
        if self._us_fetched_at is None or now - self._us_fetched_at > self.us_max_age:
            return {}
        return dict(self._us_halts)

    def status(self, listing: Listing, now: datetime) -> HaltInfo:
        if listing.is_canadian:
            row = self.db.get_halt(listing.symbol, "CA")
            if row is None:
                return HaltInfo()
            at = parse_iso(row["at"])
            if at is None or now - at > self.ca_max_age:
                return HaltInfo()
            if row["status"] == "HALTED":
                return HaltInfo(status=HaltStatus.HALTED, source=row["source"], since=at)
            return HaltInfo(status=HaltStatus.NOT_HALTED, source=row["source"], since=at)

        fresh = self._us_fetched_at is not None and now - self._us_fetched_at <= self.us_max_age
        if not fresh:
            return HaltInfo()
        info = self._us_halts.get(listing.symbol.upper())
        if info is not None:
            return info
        if listing.exchange == "NASDAQ":  # la liste Nasdaq fait foi pour ses propres titres
            return HaltInfo(status=HaltStatus.NOT_HALTED, source="NASDAQ_TRADER")
        return HaltInfo()
