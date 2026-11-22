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
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self._etag: dict[str, str] = {}
        self._modified: dict[str, str] = {}
        self.last_error: dict[str, str] = {}

    async def poll(self, feed: FeedConfig) -> list[NewsItem]:
        headers = {}
        if etag := self._etag.get(feed.name):
            headers["If-None-Match"] = etag
        if modified := self._modified.get(feed.name):
            headers["If-Modified-Since"] = modified
        try:
            resp = await self.client.get(feed.url, headers=headers, follow_redirects=True)
            if resp.status_code == 304:
                return []
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            self.last_error[feed.name] = repr(exc)
            log.warning("flux %s indisponible : %r", feed.name, exc)
            return []
        self.last_error.pop(feed.name, None)
        if etag := resp.headers.get("ETag"):
            self._etag[feed.name] = etag
        if modified := resp.headers.get("Last-Modified"):
            self._modified[feed.name] = modified
        return parse_feed(feed, resp.content, utcnow())


async def fetch_full_text(client: httpx.AsyncClient, url: str) -> str:
    """Corps complet du communiqué (seulement pour les nouvelles qui passent le filtre de mots-clés)."""
    resp = await client.get(url, follow_redirects=True)
    resp.raise_for_status()
    return html_to_text(resp.text, paragraphs_only=True)
