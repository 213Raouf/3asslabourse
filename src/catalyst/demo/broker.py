"""Courtier démo : API Alpaca « paper » (argent fictif). https://docs.alpaca.markets/us/docs/paper-trading

L'adresse est fixée dans le code et non réglable : ce bloc ne peut pas passer d'ordre réel.
"""

from __future__ import annotations

from typing import Any

import httpx

PAPER_URL = "https://paper-api.alpaca.markets"


class BrokerError(Exception):
    """`refused` : le courtier a répondu non (inutile de réessayer). Sinon : panne passagère, réponse inconnue."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status

    @property
    def refused(self) -> bool:
        return self.status is not None and 400 <= self.status < 500 and self.status not in (408, 429)


def price_str(price: float) -> str:
    """Pas de cotation acceptés par Alpaca : 2 décimales à partir de 1 $, 4 en dessous."""
    return f"{price:.2f}" if price >= 1 else f"{price:.4f}"


class AlpacaPaperBroker:
    def __init__(self, key: str, secret: str, http: httpx.AsyncClient):
        self._headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        self._http = http

    async def _call(self, method: str, path: str, *, params: dict | None = None, json: dict | None = None) -> Any:
        try:
            resp = await self._http.request(method, f"{PAPER_URL}/v2/{path}", headers=self._headers, params=params, json=json)
        except httpx.HTTPError as exc:
            raise BrokerError(f"courtier injoignable : {exc!r}") from exc
        if resp.status_code >= 400:
            try:
                message = str(resp.json().get("message") or resp.text)
            except (ValueError, AttributeError):
                message = resp.text
            raise BrokerError(f"HTTP {resp.status_code} : {message[:200]}", resp.status_code)
        return resp.json() if resp.content else None

    async def _find(self, path: str, params: dict | None = None) -> dict | None:
        try:
            return await self._call("GET", path, params=params)
        except BrokerError as exc:
            if exc.status == 404:
                return None
            raise

    async def account(self) -> dict:
        return await self._call("GET", "account")

    async def is_open(self) -> bool:
        return bool((await self._call("GET", "clock"))["is_open"])

    async def asset(self, symbol: str) -> dict | None:
        return await self._find(f"assets/{symbol}")

    async def position_qty(self, symbol: str) -> float:
        """Négatif = vente à découvert, 0 = aucune position."""
        position = await self._find(f"positions/{symbol}")
        return float(position["qty"]) if position else 0.0

    async def order(self, client_id: str) -> dict | None:
        """L'ordre et, s'il en a, ses deux ordres de sortie (`legs`)."""
        found = await self._find("orders:by_client_order_id", {"client_order_id": client_id})
        return await self._find(f"orders/{found['id']}", {"nested": "true"}) if found else None

    async def enter(self, *, symbol: str, side: str, qty: int, limit: float, stop: float, target: float, client_id: str) -> None:
        """Entrée à cours limité, avec stop et objectif gardés chez le courtier : ils restent actifs si le PC s'éteint."""
        await self._call("POST", "orders", json={
            "symbol": symbol, "side": side, "qty": str(qty), "type": "limit", "limit_price": price_str(limit), "time_in_force": "gtc",
            "order_class": "bracket", "take_profit": {"limit_price": price_str(target)}, "stop_loss": {"stop_price": price_str(stop)},
            "client_order_id": client_id,
        })  # fmt: skip

    async def close(self, *, symbol: str, side: str, qty: float, client_id: str) -> None:
        await self._call("POST", "orders", json={
            "symbol": symbol, "side": side, "qty": f"{qty:g}", "type": "market", "time_in_force": "gtc", "client_order_id": client_id,
        })  # fmt: skip

    async def cancel(self, order_id: str) -> None:
        try:
            await self._call("DELETE", f"orders/{order_id}")
        except BrokerError as exc:
            if exc.status not in (404, 422):  # 422 : déjà exécuté ou annulé, on le verra à la prochaine lecture
                raise
