"""Fournisseur statique : données de marché lues depuis un fichier JSON (tests, rejeu, mode hors-ligne)."""

from __future__ import annotations

import json
from pathlib import Path

from catalyst.models import MarketData


class StaticProvider:
    name = "static"

    def __init__(self, data: dict[str, MarketData]):
        self._data = {k.upper(): v for k, v in data.items()}

    @classmethod
    def from_file(cls, path: str | Path) -> "StaticProvider":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls({sym: MarketData.model_validate(payload) for sym, payload in raw.items()})

    def fetch(self, symbol: str) -> MarketData:
        md = self._data.get(symbol.upper())
        if md is None:
            from catalyst.timeutil import utcnow

            return MarketData(symbol=symbol, provider=self.name, fetched_at=utcnow(), errors=["unknown symbol"])
        return md.model_copy(deep=True)

    def quote(self, symbol: str) -> float | None:
        return self.fetch(symbol).last_price
