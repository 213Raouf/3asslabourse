"""« Les API existent-elles encore ? » : une requête par source, sans clé, en parallèle.

Distinction utile en CI : une adresse DISPARUE (404, 410, nom de domaine mort, format changé) est un échec ; un refus ou une
panne passagère (403, 429, 5xx, délai) n'est qu'un avertissement, car les serveurs de GitHub sont souvent bloqués.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from catalyst.config import AppConfig, FeedConfig
from catalyst.demo.broker import PAPER_URL
from catalyst.events.history import NEWS_URL
from catalyst.ingest.edgar import TICKERS_URL, sec_user_agent
from catalyst.ingest.rss import FeedPoller, parse_feed
from catalyst.ingest.stream import URL as STREAM_URL

YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/AAPL?range=5d&interval=1d"
SEC_SEARCH_URL = "https://efts.sec.gov/LATEST/search-index?q=%22PDUFA%22&forms=8-K"


@dataclass
class ApiStatus:
    name: str
    state: str  # OK | GONE | UNSURE
    note: str = ""


def verdict(status_code: int) -> str:
    if status_code in (200, 304):
        return "OK"
    return "GONE" if status_code in (404, 410) else "UNSURE"


def _failure(name: str, exc: Exception) -> ApiStatus:
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None):
        return ApiStatus(name, verdict(response.status_code), f"HTTP {response.status_code}")
    dead = any(s in str(exc).lower() for s in ("name or service not known", "nodename nor servname", "could not resolve host", "getaddrinfo"))
    return ApiStatus(name, "GONE" if dead else "UNSURE", repr(exc)[:120])


async def _check_feed(poller: FeedPoller, feed: FeedConfig) -> ApiStatus:
    try:
        resp = await poller._get(feed, {})
    except Exception as exc:  # noqa: BLE001 — httpx, curl_cffi ou filtre anti-bot
        return _failure(feed.name, exc)
    count = len(parse_feed(feed, resp.content))
    if count:
        return ApiStatus(feed.name, "OK", f"{count} éléments")
    is_feed = b"<rss" in resp.content[:2000] or b"<feed" in resp.content[:2000]
    return ApiStatus(feed.name, "UNSURE" if is_feed else "GONE", "flux vide" if is_feed else "la réponse n'est plus un flux RSS")


async def _check_json(http: httpx.AsyncClient, name: str, url: str, key: str | None, agent: str) -> ApiStatus:
    try:
        resp = await http.get(url, headers={"User-Agent": agent}, follow_redirects=True)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        return _failure(name, exc)
    try:
        data = resp.json()
    except ValueError:
        return ApiStatus(name, "GONE", "la réponse n'est plus du JSON")
    ok = bool(data) and (key is None or key in data)
    return ApiStatus(name, "OK" if ok else "GONE", "" if ok else f"champ « {key} » absent")


async def check_apis(cfg: AppConfig, http: httpx.AsyncClient) -> list[ApiStatus]:
    poller = FeedPoller(http, cfg.sources.request_timeout_seconds)
    sec = sec_user_agent(cfg.sources.user_agent)
    checks = [_check_feed(poller, f) for f in cfg.sources.feeds if f.enabled and f.url]
    if cfg.sources.halts.enabled and cfg.sources.halts.nasdaq_rss:
        checks.append(_check_halts(http, cfg.sources.halts.nasdaq_rss))
    checks.append(_check_feed(poller, FeedConfig(name="google_actualites", url=f"{NEWS_URL}?q=Apple+contract&hl=en-US&gl=US&ceid=US:en")))
    checks += [
        _check_json(http, "sec_tickers", TICKERS_URL, None, sec),
        _check_json(http, "sec_recherche", SEC_SEARCH_URL, "hits", sec),
        _check_json(http, "yahoo_cours", YAHOO_URL, "chart", "Mozilla/5.0"),
        _check_paper(http),
        _check_stream(),
    ]
    try:
        return list(await asyncio.gather(*checks))
    finally:
        await poller.aclose()


async def _check_paper(http: httpx.AsyncClient) -> ApiStatus:
    """Sans clé, un refus d'accès (401) est la bonne réponse : l'API existe."""
    try:
        resp = await http.get(f"{PAPER_URL}/v2/account")
    except httpx.HTTPError as exc:
        return _failure("alpaca_demo", exc)
    return ApiStatus("alpaca_demo", "OK" if resp.status_code == 401 else verdict(resp.status_code), f"HTTP {resp.status_code}")


async def _check_stream() -> ApiStatus:
    """Sans clé, le serveur salue par « connected » : le flux existe."""
    try:
        async with connect(STREAM_URL) as ws:
            hello = await asyncio.wait_for(ws.recv(), 10)
    except (WebSocketException, OSError, TimeoutError) as exc:
        return _failure("benzinga_direct", exc)
    return ApiStatus("benzinga_direct", "OK" if "connected" in hello else "GONE", str(hello)[:80])


async def _check_halts(http: httpx.AsyncClient, url: str) -> ApiStatus:
    try:
        resp = await http.get(url, follow_redirects=True)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        return _failure("nasdaq_halts", exc)
    return ApiStatus("nasdaq_halts", "OK" if b"<rss" in resp.content[:2000] else "GONE", "")  # liste vide = normal hors séance
