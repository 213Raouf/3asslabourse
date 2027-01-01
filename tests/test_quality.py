"""Tri de qualité : peu d'alertes en direct, et une seule liste classée le soir."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from catalyst.analyst.agents import Analysis, AnalystWorkflow, WorkflowResult
from catalyst.analyst.day_picker import DayPicks
from catalyst.config import AppConfig, load_config
from catalyst.market.fx import FxRates
from catalyst.market.scanner import Mover
from catalyst.market.static import StaticProvider
from catalyst.models import Flag, HaltInfo, MarketFeatures, PricedIn, ScoreResult, Tier
from catalyst.outcomes.shortlist import Candidate
from catalyst.pipeline import Pipeline
from catalyst.quant.quality import hold_reason, mover_priority, news_priority
from catalyst.store.db import Database
from catalyst.timeutil import ET, UTC
from tests.conftest import NOW, PUB, REPO, make_market_data, news

TITLE = "Acier Boréal obtient un contrat de 602 M$"
BODY = (
    "MONTRÉAL, le 10 juin 2026 /CNW/ - Acier Boréal inc. (TSX : ABX) annonce la signature d'un contrat ferme de 602 millions de dollars "
    "canadiens avec Hydro-Québec, d'une durée de 36 mois."
)
ANALYSIS = {
    "avis": "A_SURVEILLER", "avis_raison": "Contrat ferme.", "ce_qui_se_passe": "x", "le_signe": "x", "interpretation": "x",
    "comment_les_traders_gerent": [], "pieges": [], "a_verifier_avant": [], "invalidation": "x", "faits_web": [], "confiance": "moyenne",
}  # fmt: skip


class Recorder:
    channel = "test"

    def __init__(self):
        self.sent: list[list[dict]] = []

    async def send(self, messages):  # noqa: ANN001, ANN201
        self.sent.append(messages)
        return True, None


class FakeAnalyst:
    name = "fake"

    def __init__(self, avis: str = "A_SURVEILLER", fail: bool = False):
        self.avis, self.fail, self.calls = avis, fail, 0

    async def analyze(self, *_):  # noqa: ANN002, ANN201
        self.calls += 1
        if self.fail:
            raise RuntimeError("panne")
        return WorkflowResult(analysis=Analysis.model_validate(ANALYSIS | {"avis": self.avis}))

    async def pick_day(self, candidates, maximum):  # noqa: ANN001, ANN201
        return None


@pytest.fixture
def live() -> AppConfig:
    """Réglages réellement livrés, tri de qualité compris."""
    return load_config(REPO / "config")


@pytest.fixture
async def http():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as client:
        yield client


def features(**kw) -> MarketFeatures:
    base = dict(
        symbol="X", provider="static", computed_at=NOW, market_cap_usd=200e6, adv20_usd=3e6, session_state="OPEN", halt=HaltInfo(), rvol=5.0
    )
    return MarketFeatures(**(base | kw))


def score(**kw) -> ScoreResult:
    base = dict(
        materiality=0.6, has_monetary_model=True, tier=Tier.B, activity_confirmed=True, profile="PROBABLE", certitude=0.6, priced_in=PricedIn.FRESH
    )
    return ScoreResult(**(base | kw))


def pipeline(cfg, http, clock, *, analyst=None, **market):  # noqa: ANN001, ANN003, ANN201
    db, notifier = Database(":memory:"), Recorder()
    data = make_market_data(**market)
    pipe = Pipeline(
        cfg, db, provider=StaticProvider({"ABX.TO": data}), fx=FxRates(cfg.settings.fx, live=False), notifier=notifier, http=http,
        analyst=analyst, fetch_bodies=False, clock=lambda: clock[0],
    )  # fmt: skip
    return pipe, db, notifier


def confirmed(now: datetime) -> dict:
    """Le marché confirme : volume très élevé et cours en légère hausse."""
    return dict(now=now, pub_time=PUB, post_price=10.1, today_minute_volume=4000.0)


# --------------------------------------------------------------------------- règles
def test_only_tradable_and_confirmed_news_interrupts(live):
    q = live.settings.quality
    assert hold_reason(features(), score(), q) is None
    assert "trop petite" in hold_reason(features(market_cap_usd=20e6), score(), q)  # MRKR, 2 décembre
    assert "trop petite" in hold_reason(features(adv20_usd=22e3), score(tier=Tier.A), q)
    assert "trop petite" in hold_reason(features(market_cap_usd=None), score(), q)
    assert "pas encore confirmé" in hold_reason(features(), score(activity_confirmed=False), q)
    assert "baisse" in hold_reason(features(), score(flags=[Flag.MARKET_DISAGREES]), q)
    assert "incertaine" in hold_reason(features(), score(profile="PARI"), q)
    assert hold_reason(features(), score(tier=Tier.A, activity_confirmed=False), q) is None  # A : rachat signé, sans volume


def test_priority_order():
    strong, weak = news_priority(features(), score()), news_priority(features(), score(activity_confirmed=False))
    assert strong > weak > news_priority(features(), score(activity_confirmed=False, flags=[Flag.MARKET_DISAGREES]))
    assert mover_priority(40, 2e7, None, True) > mover_priority(200, 2e7, None, True)  # +200 % : souvent trop tard


# --------------------------------------------------------------------------- alertes en direct
async def test_unconfirmed_news_waits_then_alerts_once_when_the_market_confirms(live, http):
    clock = [NOW]
    pipe, db, notifier = pipeline(live, http, clock, now=NOW)
    result = await pipe.process(news(TITLE, BODY, source="cnw_fr", external_id="n1"))
    assert result.score.tier == Tier.B and not result.alerted and notifier.sent == []
    clock[0] = NOW + timedelta(minutes=25)
    assert await pipe.run_rechecks() == 0  # 20 min + 15 min de retard des cours canadiens
    clock[0] = NOW + timedelta(minutes=40)
    pipe.provider = StaticProvider({"ABX.TO": make_market_data(**confirmed(clock[0]))})
    assert await pipe.run_rechecks() == 1
    assert len(notifier.sent) == 1 and "ABX.TO" in notifier.sent[0][0]["content"]


async def test_news_the_market_ignores_never_alerts(live, http):
    clock = [NOW]
    pipe, _, notifier = pipeline(live, http, clock, now=NOW)
    await pipe.process(news(TITLE, BODY, source="cnw_fr", external_id="n1"))
    clock[0] = NOW + timedelta(minutes=40)
    pipe.provider = StaticProvider({"ABX.TO": make_market_data(now=clock[0])})
    assert await pipe.run_rechecks() == 1 and notifier.sent == []


async def _b_alert(pipe, n: int) -> None:  # noqa: ANN001
    """Une alerte B confirmée qui passe toutes les règles."""
    item = news(f"{TITLE} ({n})", BODY, external_id=f"b{n}")
    item.db_id = pipe.db.insert_news(item, f"h{n}", "NEW")
    from catalyst.extract.deterministic import parse
    from catalyst.extract.validate import build_catalyst

    cat = build_catalyst(item, parse(item), None, priority=["TSX"], llm_name=None, llm_attempted=False, rules_confidence=1.0)
    await pipe._alert(item, cat, features(), score(), None)
    await pipe.drain()


@pytest.mark.parametrize("analyst, sent", [(FakeAnalyst(), 2), (FakeAnalyst("IGNORER"), 0), (FakeAnalyst(fail=True), 1), (None, 1)])
async def test_ai_reads_first_and_can_drop_the_alert_but_an_outage_cannot(live, http, analyst, sent):
    pipe, db, notifier = pipeline(live, http, [NOW], analyst=analyst)
    await _b_alert(pipe, 1)
    assert len(notifier.sent) == sent  # alerte + analyse, rien, alerte seule, alerte seule
    held = db.query("SELECT error FROM alerts WHERE kind = 'held'")
    assert bool(held) == (sent == 0) and (not held or "Contrat ferme" in held[0]["error"])


async def test_daily_maximum(live, http):
    live.settings.quality.max_pings_per_day = 2
    pipe, db, notifier = pipeline(live, http, [NOW])
    for n in range(4):
        await _b_alert(pipe, n)
    assert len(notifier.sent) == 2
    assert db.query("SELECT COUNT(*) n FROM alerts WHERE kind = 'held'")[0]["n"] == 2


async def test_restarts_and_pauses_do_not_flood_the_channel(live, http):
    clock = [NOW]
    pipe, db, notifier = pipeline(live, http, clock)
    for _ in range(6):
        await pipe.announce_start()
    await pipe.check_gap(NOW)
    assert await pipe.check_gap(NOW + timedelta(hours=2)) == 120
    assert len(notifier.sent) == 1  # six redémarrages et une pause le 2 décembre : huit messages
    assert db.query("SELECT COUNT(*) n FROM alerts WHERE kind = 'gap'")[0]["n"] == 1  # noté pour le message du soir


# --------------------------------------------------------------------------- liste du soir
def _mover(symbol: str, change: float, cap: float = 300e6, volume: float = 2e7) -> Mover:
    fields = dict(symbol=symbol, region="us", name=f"{symbol} Inc.", change_pct=change, price=10.0, dollar_volume=volume, rvol=3.0, market_cap=cap)
    return SimpleNamespace(**fields)  # type: ignore[return-value]


EVENING = datetime(2026, 6, 10, 16, 20, tzinfo=ET).astimezone(UTC)


async def test_evening_list_is_ranked_short_and_sent_once(live, http):
    pipe, db, notifier = pipeline(live, http, [EVENING])
    for i in range(7):
        db.insert_mover("2026-06-10", _mover(f"UP{i}", 10 + i), NOW, None, "8-K (8.01 autre événement)", False)
    db.insert_mover("2026-06-10", _mover("TINY", 60, cap=7e6), NOW, None, "8-K (8.01 autre événement)", False)
    db.insert_mover("2026-06-10", _mover("RUMOR", 60), NOW, None, None, False)  # sans nouvelle : rien à analyser
    assert await pipe.maybe_send_digest() and not await pipe.maybe_send_digest()
    embed = notifier.sent[0][0]["embeds"][0]
    names = [f["name"] for f in embed["fields"]]
    assert len(notifier.sent) == 1 and names[0].startswith("1. UP6") and names[-1] == "État du bot" and len(names) == 6
    assert "TINY" not in str(embed) and "RUMOR" not in str(embed)


async def test_evening_list_says_when_there_is_nothing(live, http):
    pipe, _, notifier = pipeline(live, http, [EVENING])
    assert await pipe.maybe_send_digest()
    assert "Rien d'assez solide" in notifier.sent[0][0]["embeds"][0]["description"]


async def test_ai_picks_only_among_the_candidates(live):
    flow = AnalystWorkflow(live.settings.analyst, [], Database(":memory:"))
    rows = [Candidate(symbol=s, name=s, priority=50, headline="t", why=["bot"], check="bot") for s in ("AAA", "BBB", "CCC")]
    assert await flow.pick_day(rows, 2) is None  # aucun fournisseur

    async def staged(*_, **__):  # noqa: ANN002, ANN003, ANN202
        picks = [{"ticker": t, "pourquoi": f"fait {t}", "a_verifier": "dilution"} for t in ("CCC", "FAUX", "CCC", "AAA", "BBB")]
        return DayPicks.model_validate({"choix": picks}), None

    flow._stage = staged
    picked = await flow.pick_day(rows, 2)
    assert [c.symbol for c in picked] == ["CCC", "AAA"] and picked[0].why == ["fait CCC"] and rows[2].why == ["bot"]
