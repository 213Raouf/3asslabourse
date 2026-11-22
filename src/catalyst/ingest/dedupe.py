"""Déduplication : un même communiqué repris par plusieurs flux ne doit produire qu'une analyse.

On garde la trace des doublons (status DUPLICATE + duplicate_of) pour mesurer quel flux est le plus rapide.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from rapidfuzz import fuzz

from catalyst.models import NewsItem
from catalyst.store.db import Database
from catalyst.textutil import normalize_title, title_hash


class Deduplicator:
    def __init__(self, db: Database, window_hours: float = 24.0, similarity_threshold: float = 95.0):
        self.db = db
        self.window = timedelta(hours=window_hours)
        # ratio simple (pas token_set) : « XYZ annonce ses résultats » ≠ « ABC annonce ses résultats »
        self.threshold = similarity_threshold

    def already_seen(self, item: NewsItem) -> bool:
        """Même élément revu au poll suivant du même flux : on l'ignore silencieusement."""
        return self.db.news_seen(item.source, item.external_id, item.url)

    def find_duplicate(self, item: NewsItem, now: datetime) -> int | None:
        since = now - self.window
        exact = self.db.find_news_by_hash(title_hash(item.title), since)
        if exact:
            return exact
        if item.url:
            same_url = self.db.find_news_by_url(item.url, since)
            if same_url:
                return same_url
        normalized = normalize_title(item.title)
        if len(normalized) < 20:  # titres trop courts : risque de faux doublons
            return None
        for news_id, other_title in self.db.recent_titles(since):
            if fuzz.ratio(normalized, normalize_title(other_title)) >= self.threshold:
                return news_id
        return None
