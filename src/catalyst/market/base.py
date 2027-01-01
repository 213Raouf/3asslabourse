"""Interface commune des fournisseurs de données de marché (yfinance en V1, Polygon/Alpaca plus tard)."""

from __future__ import annotations

from typing import Protocol

from catalyst.models import MarketData


class MarketDataProvider(Protocol):
    name: str

    def fetch(self, symbol: str) -> MarketData:
        """Appel bloquant : le pipeline l'exécute dans un thread (asyncio.to_thread)."""
        ...

    def quote(self, symbol: str) -> float | None:
        """Dernier cours seulement, en un seul appel : pour recontrôler le prix juste avant un ordre."""
        ...
