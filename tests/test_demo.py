"""Trades démo : du signal alerté au résultat, avec un faux serveur Alpaca. Aucun accès réseau."""

import json
import sqlite3
from datetime import datetime, timedelta

import httpx
import pytest

from catalyst.config import DemoConfig
from catalyst.demo.agent import Decision
from catalyst.demo.broker import PAPER_URL, AlpacaPaperBroker
from catalyst.demo.report import demo_report
from catalyst.demo.run import start_demo
from catalyst.demo.store import BotReader, TradeStore
from catalyst.demo.trader import DemoTrader, add_sessions, entry_window, exit_time, plan
from catalyst.market.fx import FxRates
from catalyst.market.static import StaticProvider
from catalyst.pipeline import Pipeline
from catalyst.store.db import Database
from catalyst.timeutil import UTC
from conftest import NOW, make_market_data, news

BODY = "HOUSTON, June 10, 2026 /PRNewswire/ -- Acme Energy Inc. ({listing}) today announced it has been awarded a definitive US$200 million contract with Shell."


class FakeAlpaca:
    """Reproduit ce dont le bloc dépend : ordre « bracket », ordres de sortie, position."""

    def __init__(self):
        self.orders, self.position, self.open, self.refuse, self.asset, self.hosts = {}, 0, True, None, {}, set()

    def handler(self, request):  # noqa: ANN001, ANN202
        self.hosts.add(f"{request.url.scheme}://{request.url.host}")
        path, method = request.url.path.removeprefix("/v2/"), request.method
        if path == "clock":
            return httpx.Response(200, json={"is_open": self.open})
        if path.startswith("assets/"):
            return httpx.Response(200, json={"tradable": True, "shortable": True, "easy_to_borrow": True} | self.asset)
        if path.startswith("positions/"):
            return httpx.Response(200, json={"qty": str(self.position)}) if self.position else httpx.Response(404, json={})
        if path == "orders" and method == "POST":
            if self.refuse:
                return httpx.Response(self.refuse, json={"message": "non"})
            body = json.loads(request.content)
            order = {"id": f"o{len(self.orders)}", "status": "new", "filled_qty": "0", "filled_avg_price": None, "legs": None} | body
            if body.get("order_class") == "bracket":
                order["legs"] = [{"id": f"{order['id']}-{t}", "type": t, "status": "held", "filled_qty": "0"} for t in ("limit", "stop")]
            self.orders[body["client_order_id"]] = order
            return httpx.Response(200, json=order)
        if path == "orders:by_client_order_id":
            order = self.orders.get(request.url.params["client_order_id"])
            return httpx.Response(200, json=order) if order else httpx.Response(404, json={})
        order_id = path.removeprefix("orders/")
        for order in self.orders.values():
            legs = order["legs"] or []
            if method == "DELETE" and order_id in [order["id"], *(leg["id"] for leg in legs)]:
                for o in (order, *legs):
                    if o["status"] != "filled":
                        o["status"] = "canceled"
                return httpx.Response(204)
            if order["id"] == order_id:
                return httpx.Response(200, json=order)
        return httpx.Response(404, json={})

    def fill(self, order, price, qty=None):  # noqa: ANN001
        qty = qty or order.get("qty") or self.entry["qty"]
        order |= {"status": "filled", "filled_qty": str(qty), "filled_avg_price": str(price), "filled_at": "2026-06-10T14:31:00.123456789Z"}

    @property
    def entry(self):  # noqa: ANN201
        return next(iter(self.orders.values()))


class Notifier:
    channel = "test"

    def __init__(self):
        self.sent = []

    async def send(self, messages):  # noqa: ANN001, ANN201
        self.sent.append(messages)
        return True, None


async def alert(cfg, path, listing="NASDAQ: ACME", **kw):  # noqa: ANN001, ANN201
    """Une vraie alerte, produite par le pipeline du bot."""
    db, notifier = Database(path), Notifier()
    symbol = "ACME" if listing.startswith("NASDAQ") else "ACME.TO"
    md = make_market_data(symbol, currency="USD", long_name="Acme Energy Inc.", delay=0)
    async with httpx.AsyncClient() as http:
        pipe = Pipeline(cfg, db, provider=StaticProvider({symbol: md}), fx=FxRates(cfg.settings.fx, live=False), notifier=notifier,
                        http=http, fetch_bodies=False, clock=lambda: NOW)  # fmt: skip
        result = await pipe.process(news("Acme Energy awarded US$200 million contract with Shell", BODY.format(listing=listing), **kw))
    assert result.alerted
    db.close()
    return notifier.sent


@pytest.fixture
async def setup(cfg, tmp_path):  # noqa: ANN001, ANN201
    await alert(cfg, tmp_path / "bot.db")
    async with httpx.AsyncClient(transport=httpx.MockTransport((api := FakeAlpaca()).handler)) as http:
        yield make(tmp_path, api, http)


class Box:
    pass


def make(tmp_path, api, http, **market):  # noqa: ANN001, ANN201
    box = Box()
    box.api, box.now, box.asked, box.path = api, NOW, [], tmp_path
    box.decision = Decision(action="ACHETER", qualite=80, duree="1_JOUR", raison="gros contrat")

    async def decide(facts, text):  # noqa: ANN001, ANN202
        box.asked.append((facts, text))
        return box.decision

    md = make_market_data("ACME", currency="USD", delay=0)
    box.store = TradeStore(tmp_path / "demo.db")
    box.trader = DemoTrader(DemoConfig(), box.store, BotReader(tmp_path / "bot.db"), AlpacaPaperBroker("k", "s", http),
                            StaticProvider({"ACME": md.model_copy(update=market)}), decide, clock=lambda: box.now)  # fmt: skip
    box.row = lambda: dict(box.store.query("SELECT * FROM trades")[0])
    return box


def test_rules():
    cfg = DemoConfig()
    at = lambda *a: datetime(*a, tzinfo=UTC)  # noqa: E731
    assert entry_window(at(2026, 6, 10, 15, 0), cfg)[0] == at(2026, 6, 10, 15, 0)  # en séance
    assert entry_window(at(2026, 6, 10, 11, 0), cfg)[0] == at(2026, 6, 10, 13, 35)  # avant l'ouverture
    assert entry_window(at(2026, 6, 10, 19, 50), cfg)[0] == at(2026, 6, 11, 13, 35)  # 10 min avant la clôture
    assert entry_window(at(2026, 11, 25, 22, 0), cfg)[0] == at(2026, 11, 27, 14, 35)  # Thanksgiving sauté
    assert exit_time(at(2026, 11, 25, 15, 0), "1_JOUR", cfg) == at(2026, 11, 27, 17, 50)  # clôture à 13 h
    assert add_sessions(at(2027, 1, 14).date(), 2) == at(2027, 1, 19).date()
    long, short = plan("ACHETER", 10, 0.4, cfg), plan("VENDRE", 10, 0.4, cfg)
    assert long["stop"] < 10 < long["target"] and short["target"] < 10 < short["stop"]
    assert long["qty"] == 166  # 100 $ / (1,5 × 0,40 $)
    assert plan("ACHETER", 9000, 90, cfg) is None


async def test_win_from_alert_to_report(setup):
    b = setup
    await b.trader.tick()
    order = b.api.entry
    assert (order["side"], order["order_class"], order["symbol"]) == ("buy", "bracket", "ACME")
    assert float(order["stop_loss"]["stop_price"]) < 10 < float(order["take_profit"]["limit_price"])
    assert b.asked[0][0]["maintenant"]["prix_usd"] == 10 and "Shell" in b.asked[0][1]
    b.api.fill(order, 10.0)
    await b.trader.tick()
    assert b.row()["status"] == "OUVERT"
    b.api.fill(order["legs"][0], 11.0)
    await b.trader.tick()
    row = b.row()
    assert (row["status"], row["exit_reason"]) == ("FERME", "OBJECTIF")
    assert row["pnl_pct"] == pytest.approx(0.10) and row["pnl_usd"] == pytest.approx(row["qty"])
    await b.trader.tick()  # l'alerte n'est jamais tradée deux fois
    assert len(b.api.orders) == len(b.asked) == 1
    assert b.api.hosts == {PAPER_URL}
    text = demo_report(b.path / "demo.db", b.path / "bot.db")
    assert "+10.0 %" in text and "trop peu pour conclure" in text


async def test_exit_when_time_is_up_cancels_stop_first(setup):
    b = setup
    b.decision = Decision(action="VENDRE", qualite=60, duree="SEANCE", raison="r")
    await b.trader.tick()
    entry = b.api.entry
    b.api.fill(entry, 10.0)
    b.api.position = -int(entry["qty"])
    await b.trader.tick()
    b.now = datetime(2026, 6, 10, 19, 51, tzinfo=UTC)
    await b.trader.tick()
    assert {leg["status"] for leg in entry["legs"]} == {"canceled"} and len(b.api.orders) == 1
    await b.trader.tick()
    closing = list(b.api.orders.values())[1]
    assert (closing["side"], closing["qty"]) == ("buy", entry["qty"])
    await b.trader.tick()
    assert len(b.api.orders) == 2  # sortie en cours : pas de deuxième ordre
    b.api.fill(closing, 9.5)
    await b.trader.tick()
    assert (b.row()["status"], b.row()["exit_reason"]) == ("FERME", "DUREE") and b.row()["pnl_pct"] == pytest.approx(0.05)


async def test_position_closed_by_hand_is_not_reversed(setup):
    b = setup
    await b.trader.tick()
    b.api.fill(b.api.entry, 10.0)
    await b.trader.tick()
    for leg in b.api.entry["legs"]:
        leg["status"] = "canceled"
    await b.trader.tick()
    assert b.row()["status"] == "PERDU" and len(b.api.orders) == 1


async def test_unfilled_entry_is_cancelled(setup):
    b = setup
    await b.trader.tick()
    b.now += timedelta(minutes=11)
    await b.trader.tick()
    await b.trader.tick()
    assert b.row()["status"] == "NON_EXECUTE"


async def test_partial_entry_is_closed_and_left_out_of_the_report(setup):
    b = setup
    await b.trader.tick()
    b.api.entry.update(status="partially_filled", filled_qty="5", filled_avg_price="10")
    b.api.position = 5
    b.now += timedelta(minutes=11)
    for _ in range(3):
        await b.trader.tick()
    closing = list(b.api.orders.values())[1]
    assert closing["qty"] == "5"
    b.api.fill(closing, 10)
    await b.trader.tick()
    assert b.row()["exit_reason"] == "PARTIEL" and "0 trades fermés" in demo_report(b.path / "demo.db", b.path / "bot.db")


@pytest.mark.parametrize("status, expected", [(403, "REFUSE"), (503, "NON_EXECUTE")])
async def test_order_refused_or_lost(setup, status, expected):
    b = setup
    b.api.refuse = status
    await b.trader.tick()
    await b.trader.tick()
    assert b.row()["status"] == expected and len(b.asked) == 1


async def test_agent_passes_or_is_silent(setup):
    b = setup
    b.decision = None
    for _ in range(5):
        await b.trader.tick()
    assert len(b.asked) == 3 and b.row()["status"] == "ECARTE" and not b.api.orders


async def test_waits_while_market_closed_or_quote_frozen(cfg, tmp_path):
    await alert(cfg, tmp_path / "bot.db")
    async with httpx.AsyncClient(transport=httpx.MockTransport((api := FakeAlpaca()).handler)) as http:
        b = make(tmp_path, api, http, quote_time=NOW - timedelta(hours=1))
        api.open = False
        await b.trader.tick()
        api.open = True
        await b.trader.tick()
        assert b.row()["status"] == "ATTENTE" and "suspendu" in b.row()["note"] and not b.asked


@pytest.mark.parametrize("listing, symbol, status", [("TSX: ACME, NYSE: ACM", "ACM", "ATTENTE"), ("TSX: ACME", "ACME.TO", "ECARTE")])
async def test_canadian_company_uses_its_us_listing(cfg, tmp_path, listing, symbol, status):
    await alert(cfg, tmp_path / "bot.db", listing)
    async with httpx.AsyncClient() as http:
        b = make(tmp_path, FakeAlpaca(), http)
        b.trader.collect()
        assert (b.row()["symbol"], b.row()["status"]) == (symbol, status)


async def test_injected_test_news_is_never_traded(cfg, tmp_path):
    await alert(cfg, tmp_path / "bot.db", external_id="inject:x")
    assert BotReader(tmp_path / "bot.db").alerts_since(NOW - timedelta(days=1)) == []


async def test_the_bot_is_untouched(cfg, tmp_path, monkeypatch):
    """Sans clés rien ne démarre ; avec le bloc, la base du bot ne change pas d'un octet et lui reste fermée en écriture."""
    monkeypatch.delenv("ALPACA_PAPER_KEY", raising=False)
    assert start_demo(cfg, "x") is None
    await alert(cfg, tmp_path / "bot.db")
    dump = lambda: "\n".join(sqlite3.connect(tmp_path / "bot.db").iterdump())  # noqa: E731
    before = dump()
    async with httpx.AsyncClient(transport=httpx.MockTransport((api := FakeAlpaca()).handler)) as http:
        b = make(tmp_path, api, http)
        await b.trader.tick()
        assert api.orders
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            b.trader.bot.conn.execute("DELETE FROM alerts")
    assert dump() == before
