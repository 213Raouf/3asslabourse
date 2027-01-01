"""Seules les informations validées alertent ; le reste va, étiqueté, dans une seule liste classée le soir."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from catalyst.analyst.agents import Analysis, AnalystWorkflow, WorkflowResult
from catalyst.analyst.day_picker import DayPicks
from catalyst.analyst.fast_lane import FastVerdict
from catalyst.config import AppConfig, load_config
from catalyst.extract.deterministic import parse
from catalyst.extract.validate import build_catalyst
from catalyst.market.fx import FxRates
from catalyst.market.scanner import Mover
from catalyst.market.static import StaticProvider
from catalyst.models import Flag, HaltInfo, MarketFeatures, PricedIn, ScoreResult, Tier
from catalyst.outcomes.shortlist import Candidate
from catalyst.pipeline import Pipeline
from catalyst.quant.quality import is_big_enough, mover_priority, news_priority
from catalyst.store.db import Database
from catalyst.timeutil import ET, UTC
from catalyst.verify import FactCheck, apply_fact_check, news_claims, recycled_in_press, same_announcement, same_title, verify_news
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

    def __init__(self, avis: str = "A_SURVEILLER", fail: bool = False, wrong: bool = False, dates: bool = True):
        self.avis, self.fail, self.wrong, self.dates = avis, fail, wrong, dates

    async def check_facts(self, claims, text):  # noqa: ANN001, ANN201
        if self.fail:
            raise RuntimeError("panne")
        if not self.dates:
            return answer(claims, date={"verdict": "contredit", "citation": "sign the agreement no later than June 20, 2026"})
        return answer(claims, montant={"verdict": "contredit"}) if self.wrong else answer(claims)

    async def fast_check(self, claims, facts, text):  # noqa: ANN001, ANN201
        facts_read = await self.check_facts(claims, text)
        return FastVerdict(**facts_read.model_dump(), bruit=self.avis == "IGNORER", action="ACHETER", qualite=80, duree="1_JOUR", raison="r")

    async def analyze(self, *_):  # noqa: ANN002, ANN201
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


# --------------------------------------------------------------------------- règles
def test_floor(live):
    q = live.settings.quality
    assert is_big_enough(200e6, 3e6, q)
    assert not is_big_enough(20e6, 3e6, q) and not is_big_enough(200e6, 22e3, q) and not is_big_enough(None, 3e6, q)


def test_priority_order():
    strong, weak = news_priority(features(), score()), news_priority(features(), score(activity_confirmed=False))
    assert strong > weak > news_priority(features(), score(activity_confirmed=False, flags=[Flag.MARKET_DISAGREES]))
    assert mover_priority(40, 2e7, None, True) > mover_priority(200, 2e7, None, True)  # +200 % : souvent trop tard


# --------------------------------------------------------------------------- validation
def checked(title=TITLE, body=BODY, db=None, **kw):  # noqa: ANN001, ANN003, ANN201
    flags = kw.pop("flags", [])
    item = news(title, body, **kw)
    cat = build_catalyst(item, parse(item), None, priority=["TSX"], rules_confidence=1.0)
    cat.flags = [f for f in cat.flags if f != Flag.CURRENCY_ASSUMED] + flags
    return item, cat, verify_news(item, cat, db or Database(":memory:"), max_age_hours=24, recycled_days=90)


QUOTE = "annonce la signature d'un contrat ferme de 602 millions de dollars canadiens avec Hydro-Québec"


def answer(claims, **override):  # noqa: ANN001, ANN003, ANN201
    facts = [{"nom": n, "verdict": "confirme", "citation": QUOTE} | override.get(n, {}) for n in claims]
    return FactCheck(faits=facts, deja_annoncee=False, citation_deja_annoncee="")


@pytest.mark.parametrize("bad, why", [
    (dict(source_tier="MEDIA"), "officielle"),
    (dict(published=None), "inconnue"),
    (dict(published=NOW - timedelta(days=3)), "ancienne"),
    (dict(flags=[Flag.TICKER_UNCERTAIN]), "société"),
    (dict(flags=[Flag.AMOUNT_UNGROUNDED]), "introuvable"),
])  # fmt: skip
def test_bad_information_is_rejected(bad, why):
    *_, check = checked(**bad)
    assert check.state == "REJETEE" and why in " ".join(check.problems())


def test_same_contract_announced_before_is_rejected_even_with_a_new_title():
    db = Database(":memory:")
    old, old_cat, _ = checked("Hydro-Québec choisit Acier Boréal pour 602 M$", published=PUB - timedelta(days=20))
    old_cat.value_usd = 433e6
    db.insert_catalyst(db.insert_news(old, "h", "SCORED"), old_cat, None, NOW)
    item, cat, _ = checked()
    cat.value_usd = 433e6
    check = verify_news(item, cat, db, max_age_hours=24, recycled_days=90)
    assert check.state == "REJETEE" and "déjà annoncée" in check.line() + " ".join(check.problems())
    assert recycled_in_press(TITLE, PUB, [(PUB - timedelta(days=9), TITLE)]) and not recycled_in_press(TITLE, PUB, [(PUB, TITLE)])


def test_a_new_order_with_another_amount_is_not_recycled():
    assert same_title("Foo Corp receives $5 million order", "Foo Corp Receives $5 Million Order!")
    assert not same_title("Foo Corp receives $5 million order", "Foo Corp receives $6 million order")


async def test_contradicted_event_is_dropped_and_unread_one_is_labelled(live, http):
    for analyst, sent in ((FakeAnalyst(fail=True), 1), (FakeAnalyst(dates=False), 0)):
        pipe, db, notifier = pipeline(live, http, [NOW], analyst=analyst)
        quote = "Acier Boreal will sign the agreement no later than June 20, 2026"
        db.insert_event(symbol="ABX.TO", day="2026-06-20", kind="DEADLINE", by=True, title="Acier Boreal announces agreement", quote=quote, url=None,
                        source="cnw_en", level="MAJOR", amount_usd=None, t_seen=NOW, published=PUB, context=quote)  # fmt: skip
        assert await pipe.events._send_due(NOW) == sent
        assert not sent or "À confirmer" in notifier.sent[0][0]["embeds"][0]["description"]


def test_ai_must_quote_the_text_and_the_quote_must_hold_the_amount():
    item, cat, check = checked()
    claims = news_claims(cat)
    assert check.state == "A_CONFIRMER" and {"société", "événement", "montant"} <= claims.keys()

    def after(**override):  # noqa: ANN003, ANN202
        v = check.model_copy(deep=True)
        apply_fact_check(v, claims, answer(claims, **override), item.text, cat.monetary_value)
        return v

    assert after().state == "CONFIRMEE" and "pas encore de deuxième source" in after().line()
    invented = after(montant={"citation": "un contrat ferme de 602 millions signé hier à Paris"})
    assert invented.state == "A_CONFIRMER" and "montant" in invented.line()
    assert after(montant={"citation": "Acier Boréal inc. (TSX : ABX) annonce la signature"}).state == "A_CONFIRMER"  # sans le montant
    assert after(montant={"verdict": "contredit"}).state == "REJETEE"
    silent = check.model_copy(deep=True)
    apply_fact_check(silent, claims, None, item.text)
    assert silent.state == "A_CONFIRMER"


def test_second_source_must_be_the_same_announcement():
    assert same_announcement("Foo Corp wins contract with the US Army", None, "EXHIBIT 99.1 Foo Corp Wins Contract with the US Army NEW YORK")
    assert same_announcement("Another title entirely", 352.6e6, "aggregate consideration of $352,600,000 over five years")
    assert not same_announcement("Foo Corp wins contract with the US Army", 47e6, "Foo Corp appoints a new chief financial officer")


# --------------------------------------------------------------------------- alertes en direct
async def _alert(pipe, *, title=TITLE, tier=Tier.B, source_tier="OFFICIAL_WIRE") -> None:  # noqa: ANN001
    item, cat, _ = checked(title, source_tier=source_tier, external_id=title)
    item.db_id = pipe.db.insert_news(item, title, "NEW")
    await pipe._alert(item, cat, features(), score(tier=tier), None)
    await pipe.drain()


@pytest.mark.parametrize("analyst, sent", [
    (FakeAnalyst(), 2),  # alerte et analyse
    (FakeAnalyst("IGNORER"), 0),
    (FakeAnalyst(wrong=True), 0),
    (FakeAnalyst(fail=True), 0),  # ni relue ni recoupée : pas en direct
    (None, 0),
])  # fmt: skip
@pytest.mark.parametrize("fast", [True, False])
async def test_only_confirmed_news_alerts_live(live, http, analyst, sent, fast):
    live.settings.quality.fast_lane = fast
    pipe, db, notifier = pipeline(live, http, [NOW], analyst=analyst)
    await _alert(pipe)
    assert len(notifier.sent) == sent
    assert db.query("SELECT COUNT(*) n FROM alerts WHERE kind = 'held'")[0]["n"] == (0 if sent else 1)
    if sent:
        assert "Annonce officielle de la société" in notifier.sent[0][0]["content"]


async def test_sec_filing_confirms_without_the_ai(live, http, monkeypatch):
    pipe, _, notifier = pipeline(live, http, [NOW])

    async def found(item, cat, check):  # noqa: ANN001, ANN202
        check.second_source, check.second_source_url = "dépôt 8-K à la SEC", "https://sec.gov/x"

    monkeypatch.setattr(pipe, "_find_filing", found)
    await _alert(pipe, tier=Tier.A)
    assert len(notifier.sent) == 1 and "Recoupée" in notifier.sent[0][0]["content"]
    await _alert(pipe, title="Autre nouvelle sans source officielle", source_tier="MEDIA", tier=Tier.A)
    assert len(notifier.sent) == 1


async def test_restarts_and_pauses_do_not_flood_the_channel(live, http):
    clock = [NOW]
    pipe, db, notifier = pipeline(live, http, clock)
    for _ in range(6):
        await pipe.announce_start()
    await pipe.check_gap(NOW)
    assert await pipe.check_gap(NOW + timedelta(hours=2)) == 120
    assert len(notifier.sent) == 1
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
    assert embed["fields"][0]["value"].count("À confirmer") == 1  # dépôt SEC non lu : dit clairement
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
