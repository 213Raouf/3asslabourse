"""Test de bout en bout : avis de halt -> communiqué -> alerte A pendant le halt -> suivi -> rapport -> rejeu."""

from datetime import datetime, timedelta

import httpx
import pytest

from catalyst.backtest.replay import replay, replay_report
from catalyst.market.fx import FxRates
from catalyst.market.static import StaticProvider
from catalyst.models import NewsStatus, Tier
from catalyst.outcomes.report import build_report
from catalyst.outcomes.tracker import OutcomeTracker, outcome_targets
from catalyst.pipeline import Pipeline
from catalyst.store.db import Database
from catalyst.timeutil import ET, UTC, et_date
from conftest import NOW, PUB, make_market_data, news

BODY = (
    "MONTRÉAL, le 10 juin 2026 /CNW/ - Acier Boréal inc. (« Boréal » ou la « Société ») (TSX : ABX) annonce qu'elle "
    "s'est vu octroyer un contrat ferme d'une valeur de 602 millions de dollars sur une période de trois ans. "
    "Le chiffre d'affaires de l'exercice 2025 s'élevait à 310 M$."
)


class RecordingNotifier:
    channel = "test"

    def __init__(self):
        self.sent: list[list[dict]] = []

    async def send(self, messages):  # noqa: ANN001, ANN201
        self.sent.append(messages)
        return True, None


def _pipeline(cfg, db, notifier, provider, http):  # noqa: ANN001, ANN202
    return Pipeline(
        cfg, db, provider=provider, fx=FxRates(cfg.settings.fx, live=False), notifier=notifier, http=http,
        fetch_bodies=False, clock=lambda: NOW,
    )  # fmt: skip


@pytest.fixture
async def http():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as client:
        yield client


async def test_end_to_end_alert_during_halt_then_outcomes_report_and_replay(cfg, http):
    db = Database(":memory:")
    notifier = RecordingNotifier()
    provider = StaticProvider({"ABX.TO": make_market_data()})
    pipe = _pipeline(cfg, db, notifier, provider, http)

    halt = await pipe.process(news("CIRO Trading Halt - ABX", source="cnw_en", external_id="h1", published=PUB - timedelta(minutes=2)))
    assert halt.status == NewsStatus.HALT_NOTICE

    item = news("Acier Boréal obtient un contrat de 602 M$", BODY, source="cnw_fr", external_id="n1", url="https://example.com/n1")
    result = await pipe.process(item)
    assert result.status == NewsStatus.SCORED
    assert result.score.tier == Tier.A, result.score.reasons
    assert result.features.halt.status == "HALTED"
    assert result.alerted and len(notifier.sent) == 1
    assert "$ABX" in notifier.sent[0][-1]["content"]

    # le même élément revu au poll suivant est ignoré ; sa reprise par un autre flux est un doublon
    assert (await pipe.process(item)).status == "SKIPPED"
    reprint = news("Acier Boréal obtient un contrat de 602 M$", BODY, source="globenewswire_public", external_id="g1")
    assert (await pipe.process(reprint)).status == NewsStatus.DUPLICATE
    assert len(notifier.sent) == 1

    # une nouvelle sans mot-clé est journalisée mais filtrée
    assert (await pipe.process(news("Acier Boréal déclare un dividende", source="cnw_fr", external_id="d1"))).status == NewsStatus.FILTERED

    # tout est journalisé
    assert db.query("SELECT COUNT(*) AS n FROM snapshots")[0]["n"] == 1
    alert = db.query("SELECT * FROM alerts WHERE kind = 'catalyst'")[0]
    assert alert["delivered"] == 1 and alert["latency_seconds"] == pytest.approx((NOW - PUB).total_seconds())
    horizons = [r["horizon"] for r in db.query("SELECT horizon FROM outcomes ORDER BY id")]
    assert horizons == ["15m", "60m", "eod", "1d", "5d"]

    # deux jours plus tard : le titre a pris +20 % après l'alerte
    later = NOW + timedelta(days=2)
    md = make_market_data(now=later)
    md.intraday = [(t, *((12.0,) * 4 if t >= NOW else (o, h, l, c)), v) for t, o, h, l, c, v in md.intraday]
    md.daily = [(t, o, 12.0, l, 12.0 if et_date(t) >= et_date(NOW) else c, v) for t, o, h, l, c, v in md.daily]
    done = await OutcomeTracker(db, StaticProvider({"ABX.TO": md})).run_once(now=later)
    assert done == 4  # 15m, 60m, eod, 1d (5d pas encore échu)
    rows = {r["horizon"]: r for r in db.query("SELECT * FROM outcomes")}
    assert rows["15m"]["status"] == "DONE" and rows["15m"]["ret_entry"] == pytest.approx(0.2)
    assert rows["1d"]["ret_entry"] == pytest.approx(0.2) and rows["5d"]["status"] == "PENDING"

    report = build_report(db)
    assert "| Niveau A | 1 |" in report and "| A | 15m | 1 | +20.0 % |" in report

    rows = replay(db, cfg)
    assert [r.new.tier for r in rows] == [Tier.A]
    cfg.thresholds.tiers.a_min_materiality = 0.99
    rows = replay(db, cfg)
    assert rows[0].new.tier == Tier.B
    assert "A → B" in replay_report(rows)


async def test_rejected_without_ticker_and_unknown_symbol(cfg, http):
    db = Database(":memory:")
    pipe = _pipeline(cfg, db, RecordingNotifier(), StaticProvider({}), http)
    no_ticker = await pipe.process(news("Private company awarded contract", "Example Co wins a $10 million contract.", external_id="x"))
    assert no_ticker.status == NewsStatus.REJECTED and no_ticker.catalyst.reject_reason == "NO_TICKER"
    unknown = await pipe.process(news("Zeta awarded contract", "Zeta Corp. (TSX: ZZZ) wins a $10 million contract.", external_id="y"))
    assert unknown.status == NewsStatus.REJECTED and unknown.catalyst.reject_reason == "TICKER_NOT_FOUND"


async def test_tier_c_is_logged_but_not_sent(cfg, http):
    db = Database(":memory:")
    notifier = RecordingNotifier()
    md = make_market_data(market_cap=50e9, revenue=20e9)  # contrat minuscule pour une très grosse société
    pipe = _pipeline(cfg, db, notifier, StaticProvider({"ABX.TO": md}), http)
    result = await pipe.process(news("Acier Boréal obtient un contrat de 602 M$", BODY, external_id="z"))
    assert result.score.tier == Tier.C and not result.alerted and notifier.sent == []
    assert db.query("SELECT COUNT(*) AS n FROM outcomes")[0]["n"] == 5  # suivi quand même (calibration)


def test_outcome_targets_skip_weekend_and_after_close():
    wed = datetime(2026, 6, 10, 14, 30, tzinfo=UTC)
    targets = dict(outcome_targets(wed, ["15m", "eod", "1d", "5d"]))
    assert targets["15m"] == wed + timedelta(minutes=15)
    assert targets["eod"].astimezone(ET).strftime("%a %H:%M") == "Wed 16:20"
    assert targets["1d"].astimezone(ET).strftime("%a") == "Thu"
    assert targets["5d"].astimezone(ET).strftime("%a %d") == "Wed 17"
    after_close = datetime(2026, 6, 12, 21, 30, tzinfo=UTC)  # vendredi 17 h 30 HE
    assert dict(outcome_targets(after_close, ["eod"]))["eod"].astimezone(ET).strftime("%a") == "Mon"
