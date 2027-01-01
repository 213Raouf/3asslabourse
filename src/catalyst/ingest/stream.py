"""Flux de nouvelles Benzinga en direct, fourni par Alpaca avec les clés du compte démo.
https://docs.alpaca.markets/us/docs/streaming-real-time-news

Benzinga est un média, pas l'annonce officielle : ses titres n'alertent pas et ne se mélangent pas aux nouvelles validées. Ils servent à
relire tout de suite les fils officiels, et à mesurer l'avance d'un flux en direct (`catalyst speed`).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable

from pydantic import BaseModel, Field, ValidationError
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

log = logging.getLogger(__name__)

URL = "wss://stream.data.alpaca.markets/v1beta1/news"
REFUSED = {402, 409}  # clés refusées, flux non compris dans le compte : réessayer ne sert à rien
MAX_WAIT_SECONDS = 60.0
READY_SECONDS = 15.0


class Headline(BaseModel):
    id: int
    headline: str
    created_at: str
    symbols: list[str] = Field(default_factory=list)
    url: str | None = None


class StreamError(Exception):
    def __init__(self, message: str, refused: bool = False):
        super().__init__(message)
        self.refused = refused


class NewsStream:
    def __init__(self, keys: tuple[str, str], on_headline: Callable[[Headline], None], url: str = URL):
        # Par message et non par en-têtes : avec de mauvaises clés en en-tête, Alpaca se tait 10 s au lieu de les refuser (vérifié)
        self._auth = json.dumps({"action": "auth", "key": keys[0], "secret": keys[1]})
        self._on_headline = on_headline
        self._url = url
        self._wait = 1.0

    async def run_forever(self) -> None:
        while True:
            try:
                async with connect(self._url) as ws:
                    messages = self._messages(ws)
                    await asyncio.wait_for(self._subscribe(ws, messages), READY_SECONDS)
                    log.info("flux Benzinga en direct connecté")
                    self._wait = 1.0
                    async for message in messages:
                        self._receive(message)
                problem = "connexion fermée"
            except StreamError as exc:
                if exc.refused:
                    log.warning("flux Benzinga arrêté : %s", exc)
                    return
                problem = str(exc)
            except (WebSocketException, OSError, TimeoutError, ValueError) as exc:
                problem = repr(exc)
            log.info("flux Benzinga coupé (%s) : nouvel essai dans %.0f s", problem, self._wait)
            await asyncio.sleep(self._wait)
            self._wait = min(self._wait * 2, MAX_WAIT_SECONDS)

    async def check(self) -> None:
        """Connexion et abonnement, puis sortie. Lève une exception si l'un des deux échoue."""
        async with connect(self._url) as ws:
            await asyncio.wait_for(self._subscribe(ws, self._messages(ws)), READY_SECONDS)

    @staticmethod
    async def _messages(ws) -> AsyncIterator[dict]:  # noqa: ANN001
        async for frame in ws:
            for message in json.loads(frame):
                if message.get("T") == "error":
                    code = message.get("code")
                    raise StreamError(f"erreur {code} : {message.get('msg')}", refused=code in REFUSED)
                yield message

    async def _subscribe(self, ws, messages: AsyncIterator[dict]) -> None:  # noqa: ANN001
        await ws.send(self._auth)
        async for message in messages:
            if message.get("T") == "success" and message.get("msg") == "authenticated":
                await ws.send(json.dumps({"action": "subscribe", "news": ["*"]}))
            elif message.get("T") == "subscription":
                return
        raise StreamError("connexion fermée avant l'abonnement")

    def _receive(self, message: dict) -> None:
        if message.get("T") != "n":
            return
        try:
            self._on_headline(Headline.model_validate(message))
        except ValidationError as exc:
            log.warning("titre Benzinga illisible : %s", exc)
        except Exception:  # un titre en échec ne coupe pas le flux
            log.exception("titre Benzinga en échec")
