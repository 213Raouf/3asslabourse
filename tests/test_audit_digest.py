"""Audit des nouvelles écartées et bilan quotidien."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta

import pandas as pd
import pytest

from catalyst.models import Bar, Catalyst, Listing, ScoreResult, Tier
from catalyst.notify.discord import build_digest_message
from catalyst.outcomes.audit import audit_report, category, daily_frame_to_bars, reaction_from_bars, run_audit
from catalyst.outcomes.digest import summarize_day
from catalyst.store.db import Database
from catalyst.textutil import title_hash
from catalyst.timeutil import ET, UTC
from conftest import news


def _bars(closes: list[float], volumes: list[float] | None = None, last_day: date = date(2026, 11, 25)) -> list[Bar]:
    days, d = [], last_day
    while len(days) < len(closes):
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    days.reverse()
    volumes = volumes or [1000.0] * len(closes)
    return [
        Bar(datetime.combine(day, time(0, 0), tzinfo=ET).astimezone(UTC), c, c * 1.05, c * 0.95, c, v)
        for day, c, v in zip(days, closes, volumes)
    ]


def _et(day: date, hh: int, mm: int = 0) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=ET).astimezone(UTC)


def test_reaction_session_depends_on_publication_time():
    bars = _bars([1.0] * 21 + [1.0, 1.5, 1.2], volumes=[1000.0] * 22 + [9000.0, 3000.0])  # 23/11, 24/11, 25/11
    pre_market = reaction_from_bars(bars, _et(date(2026, 11, 24), 7, 30))
    assert pre_market.session == "2026-11-24" and pre_market.r_close == pytest.approx(0.5)
    assert pre_market.volume_ratio == pytest.approx(9.0) and not pre_market.in_session
    assert pre_market.r_next == pytest.approx(0.2)
    after_close = reaction_from_bars(bars, _et(date(2026, 11, 23), 16, 30))
    assert after_close.session == "2026-11-24"
    in_session = reaction_from_bars(bars, _et(date(2026, 11, 24), 11, 0))
    assert in_session.session == "2026-11-24" and in_session.in_session
    assert reaction_from_bars(bars, _et(date(2026, 11, 25), 17, 0)) is None  # séance de réaction pas encore jouée


def test_strong_move_needs_volume_and_traded_value():
    bars = _bars([1.0] * 21 + [1.5], volumes=[100_000.0] * 21 + [900_000.0])
    r = reaction_from_bars(bars, _et(date(2026, 11, 25), 7, 0))
    assert r.strong_up and not r.strong_down
    thin = reaction_from_bars(_bars([1.0] * 21 + [1.5], volumes=[1000.0] * 21 + [9000.0]), _et(date(2026, 11, 25), 7, 0))
    assert not thin.strong_up  # +50 % sur 13 500 $ échangés : pas jouable


def test_daily_frame_without_timezone_keeps_the_session_date():
    """yf.download date les barres journalières sans fuseau : minuit UTC = la veille en heure de l'Est."""
    df = pd.DataFrame(
        {"Open": [1.0, 2.0], "High": [1.0, 2.0], "Low": [1.0, 2.0], "Close": [1.0, 2.0], "Volume": [10, 20]},
        index=pd.DatetimeIndex(["2026-11-24", "2026-11-25"]),
    )
    from catalyst.timeutil import et_date

    assert [et_date(b.t).isoformat() for b in daily_frame_to_bars(df)] == ["2026-11-24", "2026-11-25"]


def test_categories():
    assert category("IDEX Metals Announces Non-Brokered Private Placement of Units") == "Financement"
    assert category("Kymera Announces Positive Results from BROADEN2 Phase 2b Trial") == "Essai clinique"
    assert category("Westward Gold Drills 7.6 Metres of 1.97 g Au/t") == "Forage / teneurs"


def test_audit_measures_filtered_news_and_lists_dismissed_movers():
    db = Database(":memory:")
    t = _et(date(2026, 11, 24), 7, 30)
    moved = news("Kymera Announces Positive Results from Phase 2b Trial", published=t, external_id="k",
                 summary="WATERTOWN -- Kymera Therapeutics, Inc. (NASDAQ: KYMR) today announced positive results.")  # fmt: skip
    db.insert_news(moved, title_hash(moved.title), "FILTERED")
    flat = news("Quiet Co Announces Webinar", published=t, external_id="q", summary="Quiet Co (TSXV: QQ) will host a webinar.")
    db.insert_news(flat, title_hash(flat.title), "FILTERED")
    no_ticker = news("Private Co raises funds", published=t, external_id="p", summary="Private Co raised money.")
    db.insert_news(no_ticker, title_hash(no_ticker.title), "FILTERED")

    def fake_fetch(symbols, start, end):
        assert sorted(symbols) == ["KYMR", "QQ.V"]
        return {
            "KYMR": _bars([100.0] * 21 + [130.0], volumes=[1e6] * 21 + [8e6], last_day=date(2026, 11, 24)),
            "QQ.V": _bars([1.0] * 22, last_day=date(2026, 11, 24)),
        }

    items = run_audit(db, t - timedelta(days=1), ["TSX", "TSXV", "NASDAQ"], 0.72, t + timedelta(days=1), fetch=fake_fetch)
    assert {i.symbol for i in items} == {"KYMR", "QQ.V"}
    report = audit_report(items, t - timedelta(days=1))
    assert "| filtrée (mots-clés) | 2 | 1 (50%) | 0 |" in report
    assert "KYMR" in report.split("Écartées qui ont fortement MONTÉ")[1].split("##")[0]


def _score(tier: Tier, total: float, reasons: list[str]) -> ScoreResult:
    return ScoreResult(materiality=total, has_monetary_model=False, tier=tier, total=total, reasons=reasons)


def test_daily_summary_explains_a_day_without_alerts():
    db = Database(":memory:")
    day = date(2026, 11, 26)
    seen = _et(day, 9, 0)
    for k, (tier, total, liquid) in enumerate([(Tier.C, 0.74, False), (Tier.C, 0.20, True), (Tier.C, 0.35, False)]):
        item = news(f"Junior {k} Receives Something", external_id=str(k), t_seen=seen, published=seen)
        nid = db.insert_news(item, title_hash(item.title), "SCORED")
        cid = db.insert_catalyst(nid, Catalyst(listing=Listing(exchange="TSXV", symbol=f"J{k}", yahoo_symbol=f"J{k}.V")), None, seen)
        score = _score(tier, total, ["nouvelle pas assez grosse pour cette société (matérialité < 0,60)"])
        score.liquidity_ok = liquid
        db.insert_score(cid, None, score, seen)
    filtered = news("Something unrelated", external_id="f", t_seen=seen)
    db.insert_news(filtered, title_hash(filtered.title), "FILTERED")

    s = summarize_day(db, day)
    assert s.news_by_status == {"SCORED": 3, "FILTERED": 1} and s.tiers == {"C": 3} and s.alerts_sent == 0
    # la raison retenue est celle qui bloque le niveau B (liquidité), pas la 1re raison listée (qui vise le niveau A)
    assert s.reasons_c[0] == ("titre trop peu échangé", 2)
    assert ("nouvelle trop petite pour la société (matérialité < 0,35)", 1) in s.reasons_c
    assert [b[0] for b in s.best_c] == ["J0.V", "J2.V", "J1.V"]
    text = build_digest_message(s, seen, ["newsfile_all"], "B")[0]["content"]
    assert "Aucune nouvelle n'a atteint le niveau B" in text and "J0.V" in text and "newsfile_all" in text
    assert summarize_day(db, day + timedelta(days=1)).news_total == 0


def test_digest_is_sent_once_per_weekday_after_the_close(cfg):
    import httpx

    from catalyst.market.fx import FxRates
    from catalyst.market.static import StaticProvider
    from catalyst.pipeline import Pipeline

    class Collect:
        channel = "test"

        def __init__(self):
            self.sent = []

        async def send(self, messages):
            self.sent.append(messages)
            return True, None

    async def run():
        db = Database(":memory:")
        notifier = Collect()
        async with httpx.AsyncClient() as http:
            p = Pipeline(cfg, db, provider=StaticProvider({}), fx=FxRates(cfg.settings.fx, live=False), notifier=notifier, http=http)
            thursday = date(2026, 11, 26)
            assert not await p.maybe_send_digest(_et(thursday, 15, 0))  # avant 16 h 15
            assert await p.maybe_send_digest(_et(thursday, 16, 20))
            assert not await p.maybe_send_digest(_et(thursday, 18, 0))  # déjà envoyé aujourd'hui
            assert not await p.maybe_send_digest(_et(date(2026, 11, 28), 17, 0))  # samedi
            assert await p.maybe_send_digest(_et(date(2026, 11, 30), 16, 30))  # lundi
            await p.announce_start()
        return notifier.sent

    sent = asyncio.run(run())
    assert len(sent) == 3 and "Bilan du 26 novembre" in sent[0][0]["content"] and "démarré" in sent[2][0]["content"]
