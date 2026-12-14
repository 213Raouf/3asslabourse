"""Déduplication : un même communiqué repris par plusieurs flux ne doit produire qu'une analyse.

On garde la trace des doublons (status DUPLICATE + duplicate_of) pour mesurer quel flux est le plus rapide.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import re

from rapidfuzz import fuzz

from catalyst.models import NewsItem
from catalyst.store.db import Database
from catalyst.textutil import fold, normalize_title, title_hash
from catalyst.timeutil import parse_iso

_FR_WORDS = re.compile(r"\b(?:de|des|du|la|le|les|et|une|un|pour|sur|avec|dans|au|aux|annonce|presente|resultats|trimestre|obtient|decroche|acquiert)\b")
_EN_WORDS = re.compile(r"\b(?:the|of|and|for|with|to|in|on|announces|reports|results|quarter|receives|wins|acquires|closes)\b")


def title_language(title: str) -> str | None:
    """« fr », « en » ou None (indécidable) : assez pour reconnaître les deux versions d'un même communiqué."""
    folded = fold(title)
    fr, en = len(_FR_WORDS.findall(folded)), len(_EN_WORDS.findall(folded))
    if fr >= 2 and fr > en:
        return "fr"
    if en >= 2 and en > fr:
        return "en"
    return None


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

    def find_translation(self, item: NewsItem, yahoo_symbol: str, window_minutes: float = 20.0) -> int | None:
        """Même émetteur, publié à quelques minutes d'intervalle, l'un en français et l'autre en anglais.

        Le titre ne permet pas de les rapprocher (CH.V, SCD.V, FLT.TO notées deux fois du 24 au 26/11) : on ne le sait
        qu'une fois le ticker extrait.
        """
        lang = title_language(item.title)
        t_item = item.t_published or item.t_seen
        if lang is None or t_item is None:
            return None
        window = timedelta(minutes=window_minutes)
        for row in self.db.recent_news_for_symbol(yahoo_symbol, t_item - timedelta(hours=6)):
            if item.db_id is not None and int(row["id"]) == item.db_id:
                continue
            t_other = parse_iso(row["t_published"] or row["t_seen"])
            if t_other is None or abs(t_other - t_item) > window:
                continue
            other_lang = title_language(row["title"])
            if other_lang is not None and other_lang != lang:
                return int(row["id"])
        return None
