"""Flux Benzinga en direct : vrai serveur WebSocket local qui parle comme Alpaca."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from websockets.asyncio.server import serve

from catalyst.ingest.stream import Headline, NewsStream, StreamError
from catalyst.outcomes.speed import speed_report
from catalyst.textutil import title_hash
from conftest import NOW, news
from test_quality import http, live, pipeline  # noqa: F401

ARTICLE = {"T": "n", "id": 7, "headline": "Acme Wins $200M Shell Contract", "created_at": "2026-06-10T14:29:00Z", "symbols": ["ACME"], "url": "u"}


class Alpaca:
    def __init__(self, error: int | None = None):
        self.error, self.connections, self.subscribed = error, 0, []

    async def handler(self, ws):  # noqa: ANN001, ANN201
        self.connections += 1
        await ws.send(json.dumps([{"T": "success", "msg": "connected"}]))
        if json.loads(await ws.recv()) != {"action": "auth", "key": "k", "secret": "s"} or self.error:
            await ws.send(json.dumps([{"T": "error", "code": self.error or 402, "msg": "non"}]))
            return
        await ws.send(json.dumps([{"T": "success", "msg": "authenticated"}]))
        self.subscribed.append(json.loads(await ws.recv()))
        await ws.send(json.dumps([{"T": "subscription", "news": ["*"]}]))
        await ws.send(json.dumps([{"T": "n", "id": "illisible"}, ARTICLE | {"id": self.connections}]))  # puis coupure


async def _run(server: Alpaca, keys=("k", "s"), until=lambda got: len(got) >= 2):  # noqa: ANN001, ANN202
    got: list[Headline] = []
    async with serve(server.handler, "127.0.0.1", 0) as srv:
        stream = NewsStream(keys, got.append, url=f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}")
        stream._wait = 0.01
        task = asyncio.create_task(stream.run_forever())
        for _ in range(300):
            if until(got) or task.done():
                break
            await asyncio.sleep(0.01)
        finished = task.done()
        task.cancel()
    return got, finished


async def test_receives_headlines_and_reconnects_after_a_cut():
    server = Alpaca()
    got, finished = await _run(server)
    assert [h.id for h in got] == [1, 2] and not finished
    assert server.subscribed[0] == {"action": "subscribe", "news": ["*"]}


@pytest.mark.parametrize("keys, error, stops", [(("faux", "s"), None, True), (("k", "s"), 409, True), (("k", "s"), 406, False)])
async def test_refused_keys_stop_it_but_a_busy_connection_is_retried(keys, error, stops):
    server = Alpaca(error)
    _, finished = await _run(server, keys, until=lambda got: server.connections >= 3)
    assert finished == stops and (server.connections == 1) == stops


async def test_check_reports_the_refusal():
    async with serve(Alpaca(402).handler, "127.0.0.1", 0) as srv:
        with pytest.raises(StreamError, match="402"):
            await NewsStream(("k", "s"), print, url=f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}").check()


async def test_headline_wakes_official_feeds_never_alerts_and_its_lead_is_measured(live, http):  # noqa: F811
    clock = [NOW]
    pipe, db, notifier = pipeline(live, http, clock)
    pipe._next_run["flux prnewswire"] = 1e9
    pipe.on_headline(Headline.model_validate(ARTICLE))
    assert "flux prnewswire" not in pipe._next_run
    pipe._next_run["flux prnewswire"] = 1e9
    clock[0] = NOW + timedelta(seconds=30)
    pipe.on_headline(Headline.model_validate(ARTICLE | {"headline": "UPDATE"}))  # même article modifié
    assert "flux prnewswire" in pipe._next_run and not notifier.sent and not db.query("SELECT 1 FROM news")

    for title, symbol in (("Acme Energy wins $200M contract with Shell", "ACME"), ("Acme Energy appoints new chief financial officer", "ACME")):
        seen = NOW + timedelta(seconds=90)
        news_id = db.insert_news(news(title, t_seen=seen, external_id=title), title_hash(title), "SCORED")
        db.conn.execute("INSERT INTO catalysts (news_id, symbol, data, created_at) VALUES (?,?,'{}','')", (news_id, symbol))
    text = speed_report(db, "absent.db")
    assert "1 titres reçus. 1 nouvelles sur 2" in text and "90 s plus tôt" in text
