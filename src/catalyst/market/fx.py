"""Taux de change vers l'USD (tous les ratios sont calculés en USD)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from catalyst.config import FxConfig
from catalyst.timeutil import utcnow

log = logging.getLogger(__name__)


class FxRates:
    def __init__(self, cfg: FxConfig, live: bool = True):
        self.cfg = cfg
        self.live = live
        self._cache: dict[str, tuple[float, datetime]] = {}

    def to_usd(self, currency: str | None) -> tuple[float | None, str]:
        """Renvoie (taux, source) avec source ∈ {identity, live, static, missing}."""
        if not currency:
            return None, "missing"
        cur = currency.upper()
        if cur == "USD":
            return 1.0, "identity"
        cached = self._cache.get(cur)
        if cached and utcnow() - cached[1] < timedelta(minutes=self.cfg.cache_minutes):
            return cached[0], "live"
        if self.live:
            rate = self._fetch_live(cur)
            if rate:
                self._cache[cur] = (rate, utcnow())
                return rate, "live"
        if cur in self.cfg.static_to_usd:
            return self.cfg.static_to_usd[cur], "static"
        return None, "missing"

    @staticmethod
    def _fetch_live(cur: str) -> float | None:
        try:
            import yfinance as yf

            hist = yf.Ticker(f"{cur}USD=X").history(period="5d", interval="1d")
            if hist is not None and not hist.empty:
                return float(hist["Close"].iloc[-1])
        except Exception as exc:
            log.info("taux %s/USD indisponible : %r", cur, exc)
        return None
