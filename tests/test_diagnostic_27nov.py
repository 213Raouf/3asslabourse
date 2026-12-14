"""Régressions du diagnostic du 27/11/2026 (« aucune alerte A ni B ») : halts canadiens jamais vus, PC en veille, flux
saturés, jours fériés, arbitrage de fusion (« sûr mais petit »), profils certitude/potentiel, scanner de marché."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import httpx
import pytest

from catalyst.extract.deterministic import detect_offer_cash, find_expected_close
from catalyst.ingest.edgar import parse_company_feed
from catalyst.market.fx import FxRates
from catalyst.market.halts import parse_halt_notice
from catalyst.market.scanner import Mover, ScannerThresholds, match_news, passes, quote_to_mover, ticker_pattern
from catalyst.market.static import StaticProvider
from catalyst.models import (
    Catalyst,
    EventType,
    Firmness,
    Flag,
    HaltInfo,
    HaltStatus,
    Listing,
    MarketFeatures,
    NewsStatus,
    Tier,
)
from catalyst.notify.discord import build_digest_message, build_gap_message, build_mover_message
from catalyst.outcomes.digest import summarize_day
from catalyst.pipeline import Pipeline, arbitrage_pending
from catalyst.quant.score import score_event
from catalyst.store.db import Database
from catalyst.textutil import title_hash
from catalyst.timeutil import ET, UTC, market_calendar_note, session_state
from conftest import NOW, news


def _et(d: date, h: int, m: int = 0) -> datetime:
    return datetime.combine(d, time(h, m), tzinfo=ET).astimezone(UTC)


class Collect:
    channel = "test"

    def __init__(self):
        self.sent: list[list[dict]] = []

    async def send(self, messages):  # noqa: ANN001, ANN201
        self.sent.append(messages)
        return True, None


@pytest.fixture
async def http():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as client:
        yield client


# --------------------------------------------------------------------------- halts canadiens
@pytest.mark.parametrize(
    "title,symbol,status",
    [
        ("Canadian Investment Regulatory Organization Trading Halt - CBI", "CBI", "HALTED"),
        ("Canadian Investment Regulatory Organization Trade Resumption - TUD", "TUD", "RESUMED"),
        ("Canadian Investment Regulatory Organization Trading Halt - ALTR.P", "ALTR.P", "HALTED"),
        ("Organisme canadien de réglementation des investissements - Arrêt des opérations - LAF", "LAF", "HALTED"),
    ],
)
def test_ciro_notices_with_the_regulator_name_in_full(title, symbol, status):
    # Titre réel du fil CNW : l'ancienne regex n'acceptait que « CIRO » -> 0 halt canadien enregistré du 23 au 27/11
    notice = parse_halt_notice(title)
    assert notice is not None and (notice.symbol, notice.status) == (symbol, status)


def test_ciro_hearing_notices_are_not_halts():
    assert parse_halt_notice("Hearing Notice - CIRO to Hold a Continuation Hearing for Donald Edward McMillan") is None
    assert parse_halt_notice("Decision Notice - CIRO Sanctions Kirishanth Chandran") is None


async def test_full_name_halt_notice_is_recorded_and_not_a_duplicate(cfg, http):
    db = Database(":memory:")
    cfg.settings.notifier.ca_halt_alerts = False
    pipe = Pipeline(cfg, db, provider=StaticProvider({}), fx=FxRates(cfg.settings.fx, live=False), notifier=None, http=http,
                    fetch_bodies=False, clock=lambda: NOW)  # fmt: skip
    first = await pipe.process(news("Canadian Investment Regulatory Organization Trading Halt - CBI", source="cnw_en", external_id="h1"))
    # deux avis presque identiques (seul le sigle change) : avant, le 2e était classé « doublon » du 1er
    second = await pipe.process(news("Canadian Investment Regulatory Organization Trading Halt - VO", source="cnw_en", external_id="h2"))
    assert first.status == second.status == NewsStatus.HALT_NOTICE
    assert pipe.halts.status(Listing(exchange="TSXV", symbol="CBI", yahoo_symbol="CBI.V"), NOW).status == HaltStatus.HALTED
    assert db.get_halt("VO", "CA")["status"] == "HALTED"


# --------------------------------------------------------------------------- calendrier
def test_us_and_canadian_calendars_differ_on_thanksgiving():
    thanksgiving, black_friday = date(2026, 11, 26), date(2026, 11, 27)
    assert session_state(_et(thanksgiving, 11), "US")[0] == "CLOSED"
    assert session_state(_et(thanksgiving, 11), "CA")[0] == "OPEN"
    assert session_state(_et(black_friday, 14), "US")[0] == "POST"  # Wall Street ferme à 13 h
    assert session_state(_et(black_friday, 14), "CA")[0] == "OPEN"
    assert session_state(_et(thanksgiving, 11))[0] == "OPEN"  # sans marché : ancien comportement (week-end seul)
    assert "Wall Street fermée" in market_calendar_note(thanksgiving)
    assert "Wall Street ferme à 13 h" in market_calendar_note(black_friday)
    assert market_calendar_note(date(2026, 11, 24)) is None


# --------------------------------------------------------------------------- arbitrage de fusion
def _deal(event=EventType.TAKEOVER_TARGET, firmness=Firmness.DEFINITIVE, cash=True, offer=175.0, months=7.0) -> Catalyst:
    return Catalyst(
        listing=Listing(exchange="NASDAQ", symbol="INSM", yahoo_symbol="INSM"), company="Insmed", event_type=event,
        firmness=firmness, offer_price_per_share=offer, offer_currency="USD", offer_price_quote_ccy=offer, offer_cash=cash,
        expected_close_months=months, expected_close_text="first half of 2027",
    )  # fmt: skip


def _feat(last: float, ref: float, *, state="OPEN", halted=False, adv=500e6, flags=()) -> MarketFeatures:
    f = MarketFeatures(
        symbol="INSM", provider="static", computed_at=NOW, quote_currency="USD", fx_to_usd=1.0, last_price=last, prev_close=ref,
        market_cap=30e9, market_cap_usd=30e9, revenue_ttm_usd=400e6, ref_price=ref, move_pct=last / ref - 1, atr=4.0,
        move_atr=(last - ref) / 4.0, adv20_usd=adv, rvol=5.0, session_state=state,
        halt=HaltInfo(status=HaltStatus.HALTED if halted else HaltStatus.NOT_HALTED),
    )  # fmt: skip
    for flag in flags:
        f.add_flag(flag)
    return f


def test_insmed_spread_at_the_open_is_a_modest_arbitrage(cfg):
    # 24/11/2026 : Sanofi paie 175 $ en espèces, clôture visée au 1er semestre 2027 ; INSM ouvre à 170 $ (veille 149 $)
    score = score_event(_deal(), _feat(170.0, 149.09), cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert score.playbook == "ARBITRAGE" and score.profile == "SUR"
    assert score.potential_pct == pytest.approx(175 / 170 - 1)
    assert score.downside_pct == pytest.approx(149.09 / 170 - 1)
    assert score.annualized_pct < cfg.thresholds.arbitrage.min_annualized
    assert score.tier == Tier.B and "écart modeste" in score.reasons[0]  # ~5 %/an : pas assez pour le niveau A


def test_wide_enough_cash_spread_reaches_tier_a_even_if_small(cfg):
    score = score_event(_deal(months=4.0), _feat(166.0, 149.09), cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert score.tier == Tier.A and score.playbook == "ARBITRAGE" and score.reasons == []
    assert score.annualized_pct > 0.08 and score.certitude >= 0.85


def test_stock_deal_or_unsigned_offer_is_not_sure(cfg):
    stock = score_event(_deal(cash=False, months=4.0), _feat(166.0, 149.09), cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert stock.tier == Tier.B and any("espèces" in r for r in stock.reasons)
    unsigned = score_event(_deal(firmness=Firmness.UNKNOWN, months=4.0), _feat(166.0, 149.09), cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert unsigned.tier != Tier.A and unsigned.profile in ("PARI", "FAIBLE")


def test_premarket_announcement_waits_for_trading_before_measuring_the_spread(cfg):
    # Annonce à 6 h : le dernier prix est encore la clôture de la veille, « l'écart » ne serait que la prime
    cat, feat = _deal(), _feat(149.09, 149.09, state="PRE")
    score = score_event(cat, feat, cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert score.playbook != "ARBITRAGE"
    assert arbitrage_pending(cat, feat)


def test_offer_cash_and_expected_close_are_read_from_the_release():
    text = "sanofi will pay $175 per share in cash. the transaction is expected to close in the first half of 2027, subject to"
    assert detect_offer_cash(text) is True
    assert find_expected_close(text, 2026, 11) == (7.0, "first half of 2027")
    assert detect_offer_cash("each share will receive 0.45 shares of acquirer common stock for each share (the exchange ratio)") is False
    assert find_expected_close("la transaction devrait etre conclue au premier trimestre de 2027", 2026, 11)[0] == 4.0


# --------------------------------------------------------------------------- profils certitude / potentiel
def test_clinical_readout_is_a_bet_and_halted_takeover_is_sure(cfg):
    clinical = Catalyst(listing=Listing(exchange="NASDAQ", symbol="XYZ", yahoo_symbol="XYZ"), event_type=EventType.CLINICAL_RESULT)
    s = score_event(clinical, _feat(10.0, 10.0), cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert s.profile in ("PARI", "FAIBLE") and "binaire" in s.certitude_reason
    takeover = _deal(offer=20.0)
    t = score_event(takeover, _feat(12.0, 12.0, halted=True), cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert t.profile == "SUR" and t.playbook == "RACHAT" and t.potential_pct == pytest.approx(20 / 12 - 1)


# --------------------------------------------------------------------------- scanner de marché
def _mover(symbol="ECX", region="us", change=38.0, price=0.81 * 3, volume=2_000_000, avg=600_000, cap=317e6) -> Mover:
    return Mover(symbol=symbol, name="ECARX Holdings Inc.", region=region, change_pct=change, price=price, volume=volume,
                 avg_volume=avg, market_cap=cap, currency="USD")  # fmt: skip


def test_scanner_thresholds_and_quote_parsing():
    q = {"symbol": "SCD.V", "shortName": "SCANDIUM CANADA", "regularMarketChangePercent": 20.8, "regularMarketPrice": 0.145,
         "regularMarketVolume": 2_500_000, "averageDailyVolume3Month": 629_846, "marketCap": 77e6, "currency": "CAD"}  # fmt: skip
    m = quote_to_mover(q, "ca")
    assert m.base_ticker == "SCD" and m.rvol == pytest.approx(2_500_000 / 629_846)
    assert passes(m, ScannerThresholds(min_price=0.10, min_dollar_volume=300_000, min_market_cap=20e6))
    assert not passes(m, ScannerThresholds())  # seuils US : penny stock et trop peu de $ échangés
    assert _mover(symbol="HPS-A.TO", region="ca").base_ticker == "HPS.A"


def test_scanner_matches_the_news_and_ignores_law_firm_spam():
    mover = _mover()
    rows = [
        {"id": 1, "title": "Kaplan Fox Encourages ECARX (NASDAQ: ECX) Investors", "summary": "", "body": "", "status": "FILTERED",
         "keyword_hits": '["exclude:law firm"]', "t_published": "2026-11-27T11:00:00+00:00", "source": "prnewswire"},
        {"id": 2, "title": "ECARX Announces US$20 million Share Repurchase Program", "summary": "ECARX Holdings Inc. (Nasdaq: ECX)",
         "body": "", "status": "FILTERED", "keyword_hits": "[]", "t_published": "2026-11-27T11:00:00+00:00", "source": "prnewswire"},
    ]  # fmt: skip
    assert match_news(rows, mover, {})["id"] == 2
    assert match_news(rows[:1], mover, {}) is None
    # même sigle coté au Canada : pas de confusion entre deux sociétés
    assert ticker_pattern(_mover(symbol="ECX.V", region="ca")).search("(Nasdaq: ECX)") is None
    assert match_news([{**rows[1], "id": 3, "summary": ""}], mover, {3: "ECX"})["id"] == 3  # ticker déjà extrait par le bot


def test_mover_message_explains_what_it_is_and_is_not(cfg):
    news_row = {"id": 2, "title": "ECARX Announces US$20 million Share Repurchase Program", "source": "prnewswire",
                "t_published": "2026-11-27T11:00:00+00:00"}  # fmt: skip
    text = build_mover_message(_mover(), news_row, status_label="écartée par le filtre de mots-clés")[0]["content"]
    assert "RÉACTION CONFIRMÉE" in text and "+38,0 %" in text and "écartée par le filtre" in text
    assert "pas une garantie" in text and len(text) <= 2000


async def test_scanner_alerts_once_per_ticker_and_day(cfg, http, monkeypatch):
    db = Database(":memory:")
    notifier = Collect()
    now = _et(date(2026, 11, 24), 10, 30)  # séance ouverte depuis 1 h
    item = news("ECARX Announces US$20 million Share Repurchase Program", "ECARX Holdings Inc. (Nasdaq: ECX) today announced",
                source="prnewswire", external_id="e1", t_seen=now - timedelta(hours=4), published=now - timedelta(hours=4))  # fmt: skip
    db.insert_news(item, title_hash(item.title), NewsStatus.FILTERED, keyword_hits=[])
    from catalyst.market.scanner import ScanResult

    calls: list[str] = []

    def fake_fetch(region, th, size=100):  # noqa: ANN001, ANN202
        calls.append(region)
        return ScanResult([_mover()] if region == "us" else [])

    monkeypatch.setattr("catalyst.pipeline.fetch_movers", fake_fetch)
    cfg.settings.scanner.edgar_lookup = False
    clock = {"t": now}
    pipe = Pipeline(cfg, db, provider=StaticProvider({}), fx=FxRates(cfg.settings.fx, live=False), notifier=notifier, http=http,
                    fetch_bodies=False, clock=lambda: clock["t"])  # fmt: skip
    assert await pipe.maybe_scan(now) == 1
    assert "ECARX" in notifier.sent[0][0]["content"]
    assert await pipe.maybe_scan(now + timedelta(minutes=6)) == 0  # même titre, même jour : pas de deuxième alerte
    row = db.query("SELECT * FROM movers")[0]
    assert row["symbol"] == "ECX" and row["alerted"] == 1 and "Repurchase" in row["explanation"]
    calls.clear()
    assert await pipe.maybe_scan(_et(date(2026, 11, 26), 10, 30)) == 0
    assert calls == ["ca"]  # Thanksgiving : Wall Street fermée, seul Toronto est scanné


# --------------------------------------------------------------------------- veille du PC, flux saturés, bilan
async def test_gap_after_sleep_is_announced_and_listed_in_the_digest(cfg, http):
    db = Database(":memory:")
    notifier = Collect()
    pipe = Pipeline(cfg, db, provider=StaticProvider({}), fx=FxRates(cfg.settings.fx, live=False), notifier=notifier, http=http,
                    fetch_bodies=False)  # fmt: skip
    day = date(2026, 11, 27)
    assert await pipe.check_gap(_et(day, 13, 49)) is None
    assert await pipe.check_gap(_et(day, 13, 50)) is None
    assert await pipe.check_gap(_et(day, 19, 13)) == pytest.approx(323.0)
    assert "5,4 h" in notifier.sent[-1][0]["content"]
    s = summarize_day(db, day)
    assert s.gaps and s.calendar_note and "Wall Street ferme à 13 h" in s.calendar_note
    text = build_digest_message(s, None, [], "B", overflows=[("prnewswire", _et(day, 8, 2))])[0]["content"]
    assert "Pause du bot" in text and "prnewswire ×1" in text and "Wall Street ferme à 13 h" in text


async def test_feed_returning_only_new_items_is_flagged_as_saturated(cfg, http):
    db = Database(":memory:")
    clock = {"t": NOW}
    pipe = Pipeline(cfg, db, provider=StaticProvider({}), fx=FxRates(cfg.settings.fx, live=False), notifier=None, http=http,
                    fetch_bodies=False, clock=lambda: clock["t"])  # fmt: skip
    feed = next(f for f in cfg.sources.feeds if f.name == "prnewswire")
    first = [news(f"Old release {i}", source="prnewswire", external_id=f"o{i}") for i in range(20)]
    pipe._detect_overflow([feed], [first])  # 1re lecture : jamais « saturé »
    for item in first:
        db.insert_news(item, title_hash(item.title), NewsStatus.FILTERED)
    clock["t"] = NOW + timedelta(seconds=30)
    pipe._detect_overflow([feed], [first])  # rien de neuf
    burst = [news(f"Burst release {i}", source="prnewswire", external_id=f"b{i}") for i in range(20)]
    clock["t"] = NOW + timedelta(seconds=60)
    pipe._detect_overflow([feed], [burst])
    assert [f for f, _ in pipe.overflows] == ["prnewswire"]


def test_gap_message_wording():
    text = build_gap_message(_et(date(2026, 11, 27), 13, 49), _et(date(2026, 11, 27), 19, 13))[0]["content"]
    assert "5,4 h" in text and "veille" in text


# --------------------------------------------------------------------------- EDGAR
def test_edgar_company_feed_items():
    atom = """<?xml version="1.0" encoding="ISO-8859-1" ?><feed xmlns="http://www.w3.org/2005/Atom">
    <entry><category term="8-K" label="form type"/><link href="https://www.sec.gov/Archives/x-index.htm"/>
    <summary type="html">&lt;b&gt;Filed:&lt;/b&gt; 2026-11-24 &lt;br&gt;Item 1.01: Entry into a Material Definitive Agreement
    &lt;br&gt;Item 7.01: Regulation FD Disclosure&lt;br&gt;Item 9.01: Financial Statements and Exhibits</summary>
    <title>8-K  - Current report</title><updated>2026-11-24T06:04:00-05:00</updated></entry></feed>"""
    filings = parse_company_feed(atom)
    assert len(filings) == 1 and filings[0].items == ["1.01", "7.01", "9.01"]
    assert "accord important signé" in filings[0].label() and "9.01" not in filings[0].label()
    assert filings[0].filed_at == datetime(2026, 11, 24, 11, 4, tzinfo=UTC)


def test_flags_survive_for_extended_hours_arbitrage(cfg):
    # pré-marché AVEC transactions après l'annonce : l'écart est mesurable (prix du pré-marché)
    score = score_event(_deal(months=4.0), _feat(166.0, 149.09, state="PRE", flags=(Flag.EXTENDED_HOURS,)), cfg.thresholds,
                        cfg.margins, cfg.settings.paper)  # fmt: skip
    assert score.playbook == "ARBITRAGE"
