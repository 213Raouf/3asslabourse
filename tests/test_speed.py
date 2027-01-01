"""Vitesse : voie rapide, trades annulés quand c'est trop tard, lecture en parallèle, chronomètre."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest

from catalyst.analyst.agents import AnalystWorkflow
from catalyst.analyst.backends import LLMResult
from catalyst.analyst.gateway import Gateway
from catalyst.config import RetryConfig
from catalyst.demo.broker import AlpacaPaperBroker
from catalyst.demo.trader import moved_too_far
from catalyst.ingest.dedupe import Deduplicator
from catalyst.models import Tier
from catalyst.outcomes.speed import speed_report
from catalyst.store.db import Database
from catalyst.textutil import title_hash
from conftest import NOW, PUB, news
from test_demo import FakeAlpaca, alert, make
from test_quality import QUOTE, TITLE, FakeAnalyst, _alert, checked, features, http, live, pipeline, score  # noqa: F401

CLAIMS = ("société", "événement", "montant", "signature")


class Backend:
    """Fournisseur IA simulé : compte les appels, et peut faire attendre ceux qui ne sont pas urgents."""

    name, supports_search = "fake", False

    def __init__(self):
        self.calls, self.hold = [], asyncio.Event()

    def model_for(self, role):  # noqa: ANN001, ANN201
        return role

    def adapt_to_error(self, message):  # noqa: ANN001, ANN201
        return False

    async def generate(self, role, **_):  # noqa: ANN001, ANN003, ANN201
        self.calls.append(role)
        if role != "fast":
            await self.hold.wait()
        facts = [{"nom": n, "verdict": "confirme", "citation": QUOTE} for n in CLAIMS]
        return LLMResult(model="m", text=json.dumps({
            "faits": facts, "deja_annoncee": False, "citation_deja_annoncee": "", "bruit": False, "action": "ACHETER", "qualite": 80,
            "duree": "1_JOUR", "raison": "gros contrat",
        }))  # fmt: skip


# --------------------------------------------------------------------------- voie rapide
async def test_one_ai_call_then_alert_even_while_an_analysis_is_running(live, http):  # noqa: F811
    backend = Backend()
    flow = AnalystWorkflow(live.settings.analyst, [(backend, Gateway("fake", requests_per_minute=0, max_concurrency=1, retry=RetryConfig()))],
                           Database(":memory:"), dossier_fetcher=lambda s: {})  # fmt: skip
    pipe, db, notifier = pipeline(live, http, [NOW], analyst=flow)
    busy = asyncio.create_task(flow.check_facts({}, "autre nouvelle"))  # occupe la seule place normale
    await asyncio.sleep(0)
    item, cat, _ = checked()
    item.db_id = db.insert_news(item, "h", "NEW")
    catalyst_id = db.insert_catalyst(item.db_id, cat, None, NOW)
    score_id = db.insert_score(catalyst_id, None, score(), NOW)
    await asyncio.wait_for(pipe._verify_then_alert(item, cat, features(last_price=12.5), score(), score_id, True), 5)
    assert backend.calls == ["analyst", "fast"] and len(notifier.sent) == 1  # l'analyse complète viendra après
    saved = db.query("SELECT * FROM decisions")[0]
    assert saved["price"] == 12.5 and json.loads(saved["data"])["action"] == "ACHETER"
    assert [r["stage"] for r in db.query("SELECT stage FROM timings ORDER BY rowid")] == ["VALIDEE_RAPIDE", "ALERTEE"]
    for task in (busy, *pipe._background):
        task.cancel()


@pytest.mark.parametrize("state, fast_calls", [("OPEN", 1), ("CLOSED", 0)])
async def test_slow_or_off_hours_news_takes_the_normal_way(live, http, state, fast_calls):  # noqa: F811
    class Slow(FakeAnalyst):
        asked = 0

        async def fast_check(self, *_):  # noqa: ANN002, ANN202
            self.asked += 1
            await asyncio.sleep(30)

    live.settings.quality.fast_timeout_seconds = 0.05
    pipe, db, notifier = pipeline(live, http, [NOW], analyst=(analyst := Slow()))
    item, cat, _ = checked()
    item.db_id = db.insert_news(item, "h", "NEW")
    await pipe._verify_then_alert(item, cat, features(session_state=state), score(), None, True)
    assert analyst.asked == fast_calls and len(notifier.sent) == 2
    assert not db.query("SELECT 1 FROM decisions") and db.query("SELECT 1 FROM timings WHERE stage = 'VALIDEE'")


async def test_news_already_in_the_press_is_still_rejected(live, http, monkeypatch):  # noqa: F811
    pipe, _, notifier = pipeline(live, http, [NOW], analyst=FakeAnalyst())

    async def seen(*_):  # noqa: ANN002, ANN202
        await asyncio.sleep(0.05)
        return "2026-06-01T00:00:00+00:00"

    monkeypatch.setattr(pipe, "_seen_in_press", seen)
    await _alert(pipe, tier=Tier.A)
    assert not notifier.sent


# --------------------------------------------------------------------------- trop tard pour trader
def test_only_a_move_in_the_trade_direction_is_too_late():
    kw = dict(atr=0.4, max_drift_pct=1, max_atr=2)
    assert moved_too_far("ACHETER", 10.05, 10, 10, **kw) is None
    assert "pendant la décision" in moved_too_far("ACHETER", 10.2, 10, 10, **kw)
    assert "depuis la nouvelle" in moved_too_far("ACHETER", 10.9, 10.9, 10, **kw)
    assert moved_too_far("ACHETER", 9, 10, 10, **kw) is None
    assert "pendant la décision" in moved_too_far("VENDRE", 9.8, 10, 10, **kw)


@pytest.fixture
async def box(cfg, tmp_path):  # noqa: ANN001, ANN201
    await alert(cfg, tmp_path / "bot.db")
    async with httpx.AsyncClient(transport=httpx.MockTransport((api := FakeAlpaca()).handler)) as client:
        b = make(tmp_path, api, client)
        assert isinstance(b.trader.broker, AlpacaPaperBroker)
        yield b


def _ready(box, price: float) -> None:  # noqa: ANN001
    db = Database(box.path / "bot.db")
    score_id = db.query("SELECT id FROM scores")[0]["id"]
    db.save_decision(score_id, json.dumps({"action": "ACHETER", "qualite": 80, "duree": "1_JOUR", "raison": "r"}), price, NOW)
    db.close()


async def test_ready_decision_is_used_without_asking_again(box):
    _ready(box, 10.0)
    await box.trader.tick()
    assert not box.asked and box.row()["status"] == "ENVOI" and box.row()["quality"] == 80


async def test_price_gone_since_the_decision(box):
    _ready(box, 9.8)  # l'IA a vu 9,80 $, le titre vaut 10 $
    await box.trader.tick()
    assert box.row()["note"] == "prix parti pendant la décision" and not box.api.orders


async def test_price_gone_while_the_agent_thinks(box, monkeypatch):
    monkeypatch.setattr(box.trader.provider, "quote", lambda symbol: 10.5)
    await box.trader.tick()
    assert len(box.asked) == 1 and box.row()["note"] == "prix parti pendant la décision" and not box.api.orders


async def test_late_decision_is_dropped_but_not_after_a_halt(box, cfg, tmp_path):
    box.now = NOW + timedelta(seconds=181)
    await box.trader.tick()
    assert box.row()["note"] == "décision trop lente" and not box.asked and not box.api.orders
    box.store.update(1, status="ATTENTE", race_from=None)  # titre suspendu puis repris : le chrono ne compte plus
    await box.trader.tick()
    assert box.row()["status"] == "ENVOI"


async def test_new_alert_is_seen_within_a_second(box, monkeypatch):
    naps = []

    async def nap(seconds):  # noqa: ANN001, ANN202
        naps.append(seconds)
        if len(naps) == 3:
            db = Database(box.path / "bot.db")
            db.conn.execute("INSERT INTO alerts (kind, channel, t_alert, delivered, score_id, news_id) SELECT kind, channel, t_alert, 1, score_id, news_id FROM alerts")
            db.conn.commit()
            db.close()
        if len(naps) > 5:
            raise asyncio.CancelledError

    monkeypatch.setattr("catalyst.demo.trader.asyncio.sleep", nap)
    ticks = []
    tick = box.trader.tick

    async def counted():  # noqa: ANN202
        ticks.append(len(naps))
        await tick()

    monkeypatch.setattr(box.trader, "tick", counted)
    with pytest.raises(asyncio.CancelledError):
        await box.trader.run_forever()
    assert ticks == [0, 3] and set(naps) == {1}


# --------------------------------------------------------------------------- lecture
async def test_slow_feed_does_not_delay_the_others_and_twins_are_caught(cfg, http, monkeypatch):  # noqa: F811
    pipe, db, _ = pipeline(cfg, http, [NOW])
    cfg.sources.halts.enabled = False
    fast, slow = cfg.sources.feeds[0], next(f for f in cfg.sources.feeds if f.name == "prnewswire")
    cfg.sources.feeds = [fast, slow]
    release = asyncio.Event()

    async def poll(feed):  # noqa: ANN001, ANN202
        if feed is slow:
            await release.wait()
        return [news("Acier Boréal déclare un dividende spécial", source=feed.name, external_id=feed.name)]

    monkeypatch.setattr(pipe.poller, "poll", poll)
    cycle = asyncio.create_task(pipe.poll_once())
    for _ in range(50):
        await asyncio.sleep(0)
    assert [r["source"] for r in db.query("SELECT source FROM news")] == [fast.name]
    release.set()
    assert await cycle == {"FILTERED": 1, "DUPLICATE": 1}


async def test_same_release_read_at_the_same_moment_is_analysed_once(cfg, monkeypatch):
    async def page(request):  # noqa: ANN001, ANN202
        await asyncio.sleep(0.01)
        return httpx.Response(200, text="<p>texte</p>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(page)) as client:
        pipe, _, _ = pipeline(cfg, client, [NOW])
        pipe.fetch_bodies = True
        pair = [news(TITLE, source=s, external_id=s, url=f"https://{s}.test/1") for s in ("cnw_en", "globenewswire_public")]
        statuses = [r.status for r in await asyncio.gather(*(pipe.process(i) for i in pair))]
    assert statuses.count("DUPLICATE") == 1


def test_duplicate_index_follows_the_database():
    db = Database(":memory:")
    dedupe = Deduplicator(db, window_hours=24)
    add = lambda t, seen=NOW, status="FILTERED": db.insert_news(news(t, t_seen=seen), title_hash(t), status)  # noqa: E731
    old = add("Foo Corp announces a very large contract", NOW - timedelta(hours=23))
    same = news("Foo Corp announces a very large contracts")
    assert dedupe.find_duplicate(same, NOW) == old
    assert dedupe.find_duplicate(same, NOW + timedelta(hours=2)) is None  # sortie de la fenêtre
    fresh = add("Foo Corp announces a very large contracte")
    assert dedupe.find_duplicate(same, NOW) == fresh
    db.update_news(fresh, status="DUPLICATE")
    assert dedupe.find_duplicate(same, NOW) is None


async def test_loop_survives_a_broken_job_and_keeps_reading(cfg, http, monkeypatch):  # noqa: F811
    pipe, _, _ = pipeline(cfg, http, [NOW])
    monkeypatch.setattr("catalyst.pipeline.LOOP_SECONDS", 0.01)
    cfg.sources.feeds = cfg.sources.feeds[:1]
    cfg.sources.feeds[0].poll_seconds = 0.01
    reads = []

    async def poll(feed):  # noqa: ANN001, ANN202
        reads.append(feed.name)
        return []

    async def broken():  # noqa: ANN202
        raise RuntimeError("panne")

    for target, name in ((pipe.poller, "poll"),):
        monkeypatch.setattr(target, name, poll)
    for target, name in ((pipe, "maybe_scan"), (pipe, "check_gap"), (pipe.events, "tick"), (pipe.tracker, "run_once")):
        monkeypatch.setattr(target, name, broken)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(pipe.run_forever(), 0.3)
    assert len(reads) > 3


# --------------------------------------------------------------------------- chronomètre
async def test_speed_report_compares_fast_and_slow_trades(box):
    await box.trader.tick()
    box.store.update(1, status="FERME", pnl_usd=50, pnl_pct=0.05, exit_reason="OBJECTIF", submitted_at=(NOW + timedelta(seconds=40)).isoformat())
    db = Database(box.path / "bot.db")
    db.conn.execute("UPDATE timings SET stage = stage, at = ? WHERE stage = 'ALERTEE'", ((NOW + timedelta(seconds=12)).isoformat(),))
    text = speed_report(db, str(box.path / "demo.db"))
    assert f"| Parution → lue par le bot | 1 | {int((NOW - PUB).total_seconds() / 60)} min |" in text
    assert "| **Lue → alerte reçue** | 1 | 12 s |" in text and "| moins de 1 min | 1 | 100 % | +5.0 % |" in text
    assert "trop peu pour conclure" in text and "Aucune alerte" in speed_report(Database(":memory:"), "absent.db")
