"""Lecture des flux RSS/Atom officiels (httpx asynchrone + feedparser), avec cache ETag."""

from __future__ import annotations

import logging
from datetime import datetime

import feedparser
import httpx

from catalyst.config import FeedConfig
from catalyst.ingest.html import html_to_text
from catalyst.models import NewsItem
from catalyst.timeutil import UTC, utcnow

log = logging.getLogger(__name__)


def _struct_to_dt(value) -> datetime | None:  # noqa: ANN001
    if not value:
        return None
    try:
        return datetime(*value[:6], tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def entry_to_item(feed: FeedConfig, entry, seen_at: datetime) -> NewsItem | None:  # noqa: ANN001
    title = (entry.get("title") or "").strip()
    if not title:
        return None
    link = entry.get("link") or None
    return NewsItem(
        source=feed.name,
        source_tier=feed.tier,
        external_id=entry.get("id") or entry.get("guid") or link,
        url=link,
        title=html_to_text(title),
        summary=html_to_text(entry.get("summary") or entry.get("description") or ""),
        t_published=_struct_to_dt(entry.get("published_parsed") or entry.get("updated_parsed")),
        t_seen=seen_at,
    )


def parse_feed(feed: FeedConfig, content: bytes | str, seen_at: datetime | None = None) -> list[NewsItem]:
    parsed = feedparser.parse(content)
    seen_at = seen_at or utcnow()
    items = [entry_to_item(feed, e, seen_at) for e in parsed.entries]
    return [i for i in items if i is not None]


class FeedPoller:
    def __init__(self, client: httpx.AsyncClient, timeout: float = 15.0):
        self.client = client
        self.timeout = timeout
        self._etag: dict[str, str] = {}
        self._modified: dict[str, str] = {}
        self._browser = None  # AsyncSession curl_cffi, créée à la demande
        self._content: dict[str, int] = {}  # empreinte du dernier contenu : un flux identique n'est pas relu
        self.last_error: dict[str, str] = {}

    async def _get(self, feed: FeedConfig, headers: dict[str, str]):  # noqa: ANN202
        if not feed.impersonate:
            resp = await self.client.get(feed.url, headers=headers, follow_redirects=True)
            if resp.status_code != 304:  # 304 = rien de neuf, pas une erreur
                resp.raise_for_status()
            return resp
        if self._browser is None:
            from curl_cffi.requests import AsyncSession

            self._browser = AsyncSession(impersonate="chrome")
        resp = await self._browser.get(feed.url, headers=headers, timeout=self.timeout, allow_redirects=True)
        # Un filtre anti-bot répond 200/202 avec du HTML : on ne le prend pas pour un flux valide.
        if resp.status_code != 304:
            resp.raise_for_status()
            if not resp.content.lstrip().startswith(b"<?xml") and b"<rss" not in resp.content[:500]:
                raise ValueError(f"réponse non-XML (HTTP {resp.status_code}, {len(resp.content)} octets)")
        return resp

    async def aclose(self) -> None:
        if self._browser is not None:
            await self._browser.close()
            self._browser = None

    async def poll(self, feed: FeedConfig) -> list[NewsItem]:
        headers = {}
        if etag := self._etag.get(feed.name):
            headers["If-None-Match"] = etag
        if modified := self._modified.get(feed.name):
            headers["If-Modified-Since"] = modified
        try:
            resp = await self._get(feed, headers)
            if resp.status_code == 304:
                self.last_error.pop(feed.name, None)
                return []
        except Exception as exc:  # httpx.HTTPError, curl_cffi RequestsError, ValueError (anti-bot)
            self.last_error[feed.name] = repr(exc)
            log.warning("flux %s indisponible : %r", feed.name, exc)
            return []
        self.last_error.pop(feed.name, None)
        if etag := resp.headers.get("ETag"):
            self._etag[feed.name] = etag
        if modified := resp.headers.get("Last-Modified"):
            self._modified[feed.name] = modified
        digest = hash(resp.content)
        if self._content.get(feed.name) == digest:  # ex. TheNewswire : 600 ko sans cache, 0,3 s de lecture pour rien
            return []
        items = parse_feed(feed, resp.content, utcnow())
        self._content[feed.name] = digest
        return items


async def fetch_full_text(client: httpx.AsyncClient, url: str) -> str:
    """Corps complet du communiqué (seulement pour les nouvelles qui passent le filtre de mots-clés)."""
    resp = await client.get(url, follow_redirects=True)
    resp.raise_for_status()
    return html_to_text(resp.text, paragraphs_only=True)
