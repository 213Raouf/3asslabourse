"""Radar d'événements à venir : extraction des dates, tendance, alertes et rappels."""

from datetime import date, datetime, timedelta

import httpx
import pytest

from catalyst.analyst.event_judge import EventVerdict
from catalyst.config import EventsFile, ManualEvent
from catalyst.events.extract import EventKind, extract_events
from catalyst.events.history import PastContract, measure, parse_news, short_name, summarize
from catalyst.events.major import is_major, major_from_history
from catalyst.ingest.edgar import parse_search
from catalyst.market.fx import FxRates
from catalyst.market.static import StaticProvider
from catalyst.models import Bar
from catalyst.pipeline import Pipeline
from catalyst.quant.trend import compute_trend
from catalyst.store.db import Database
from catalyst.timeutil import UTC
from conftest import make_market_data, news

PUB = datetime(2026, 12, 10, 14, 25, tzinfo=UTC)
TODAY = date(2026, 12, 10)
FRMI = (
    "AMARILLO, Texas, Dec. 10, 2026 /PRNewswire/ -- Fermi Inc. (NASDAQ: FRMI) announced it was selected for up to $50 million. "
    "The award is contingent upon, among other things, Fermi TX Nuclear, LLC accepting the formal grant award agreement and "
    "executing the agreement no later than January 6, 2027."
)


def kinds(text, today=TODAY):  # noqa: ANN001, ANN201
    return [(e.day, e.kind) for e in extract_events(text, today)]


def test_frmi_grant_deadline():
    (event,) = extract_events(FRMI, TODAY)
    assert (event.day, event.kind, event.by) == (date(2027, 1, 6), EventKind.CONTRACT, True)
    assert event.quote.startswith("The award is contingent")


@pytest.mark.parametrize(
    "text, day, kind",
    [
        ("The FDA assigned a PDUFA target action date of March 15, 2027.", date(2027, 3, 15), EventKind.REGULATORY),
        ("A special meeting of shareholders to approve the merger agreement will be held on Jan. 20, 2027.", date(2027, 1, 20), EventKind.VOTE),
        ("The City Council will consider the water contract at its meeting on January 12.", date(2027, 1, 12), EventKind.HEARING),
        ("Le contrat doit être signé au plus tard le 15 janvier 2027.", date(2027, 1, 15), EventKind.CONTRACT),
        ("The customer may terminate the sublease if terms are not agreed by March 31, 2027.", date(2027, 3, 31), EventKind.DEADLINE),
        # Phrases réelles : 8-K de FRMI (prêt) et fil PR Newswire du 31/12/2026
        ("In the event the Agent has not received an executed copy of an Approved Customer Agreement by January 31, 2027, Borrower "
         "shall prepay each Note in full.", date(2027, 1, 31), EventKind.DEADLINE),
        ("The FDA's Pharmacy Compounding Advisory Committee is scheduled to meet on February 17 and 18, 2027, to consider additional "
         "peptide substances.", date(2027, 2, 17), EventKind.REGULATORY),
        ("Acme will report fourth quarter financial results on February 3, 2027.", date(2027, 2, 3), EventKind.EARNINGS),
        ("Acme will present at the J.P. Morgan Healthcare Conference on January 11, 2027.", date(2027, 1, 11), EventKind.CONFERENCE),
    ],
)
def test_kinds(text, day, kind):
    assert kinds(text) == [(day, kind)]


@pytest.mark.parametrize(
    "text",
    [
        "The Company signed the agreement on December 2, 2026.",  # passé
        "A dividend of $0.10 is payable on January 15, 2027 under the agreement signed in May.",
        "The contract award covers 5.00% convertible notes due January 15, 2027.",
        "A replay of the conference call will be available until January 20, 2027.",
        "The agreement was signed and runs for many years, to June 30, 2031.",  # hors horizon
        "So long as Executive executes this Release on or after the Separation Date, received no later than January 12, 2027.",
        "ServiceNow Investors: February 11, 2027, Filing Deadline in Securities Fraud Class Action",
        # Réel (NUVB) : la FDA a déjà répondu
        "The FDA approved the drug four months ahead of the January 4, 2027, target action date.",
        "We may sign an agreement next year.",  # aucune date
        "The office reopens on January 4, 2027.",  # date sans événement
    ],
)
def test_noise_is_ignored(text):
    assert kinds(text) == []


def _bars(closes):  # noqa: ANN001, ANN202
    start = datetime(2026, 9, 1, tzinfo=UTC)
    return [Bar(start + timedelta(days=i), c, c * 1.01, c * 0.99, c, 1000.0) for i, c in enumerate(closes)]


def test_trend():
    assert compute_trend(_bars([10 + i * 0.1 for i in range(60)])).label == "HAUSSIÈRE"
    down = compute_trend(_bars([10 - i * 0.1 for i in range(60)]))
    assert down.label == "BAISSIÈRE" and any("le marché doute" in n for n in down.notes)
    assert compute_trend(_bars([10.0] * 60)).label == "INDÉCISE"
    assert compute_trend(_bars([10.0] * 5)).label == "INCONNUE"


class Recorder:
    channel = "test"

    def __init__(self, ok=True):  # noqa: ANN001
        self.sent, self.ok = [], ok

    async def send(self, messages):  # noqa: ANN001, ANN201
        self.sent.append(messages[0])
        return self.ok, None if self.ok else "HTTP 500"


class Clock:
    def __init__(self, now):  # noqa: ANN001
        self.now = now

    def __call__(self):  # noqa: ANN204
        return self.now


@pytest.fixture
async def setup(cfg):  # noqa: ANN001, ANN201
    cfg.settings.events.sec_enabled = False
    cfg.events = EventsFile(watchlist=["FRMI"])
    clock, rec = Clock(PUB + timedelta(minutes=5)), Recorder()
    md = lambda s, cap=1e9: make_market_data(s, now=PUB, currency="USD", market_cap=cap, long_name=f"{s} Inc.", delay=0)  # noqa: E731
    provider = StaticProvider({"FRMI": md("FRMI"), "HUGE": md("HUGE", 500e9)})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as http:
        pipe = Pipeline(cfg, Database(":memory:"), provider=provider, fx=FxRates(cfg.settings.fx, live=False), notifier=rec,
                        http=http, fetch_bodies=False, clock=clock)  # fmt: skip
        yield pipe, clock, rec


def _events(rec):  # noqa: ANN001, ANN202
    return [m["embeds"][0]["title"] for m in rec.sent if m.get("embeds") and ("À VENIR" in m["embeds"][0]["title"] or "RAPPEL" in m["embeds"][0]["title"])]


async def test_discovery_then_reminders_without_duplicates(setup):
    pipe, clock, rec = setup
    await pipe.process(news("Fermi America Selected for up to $50 Million Award", FRMI, published=PUB, t_seen=PUB))
    await pipe.events.tick(force=True)
    await pipe.events.tick(force=True)
    assert len(_events(rec)) == 1 and "À VENIR — FRMI" in _events(rec)[0]
    embed = next(m["embeds"][0] for m in rec.sent if m.get("embeds") and "À VENIR" in m["embeds"][0]["title"])
    assert "au plus tard mercredi 6 janvier 2027 (dans 27 jours)" in embed["description"]
    assert [f["name"] for f in embed["fields"]] == ["La nouvelle", "Tendance du titre", "Les deux scénarios", "Trader ou éviter ?"]

    for day, expected in ((datetime(2026, 12, 20, 15, tzinfo=UTC), 1), (datetime(2026, 12, 30, 15, tzinfo=UTC), 2),
                          (datetime(2027, 1, 2, 15, tzinfo=UTC), 2), (datetime(2027, 1, 5, 15, tzinfo=UTC), 3),
                          (datetime(2027, 1, 6, 15, tzinfo=UTC), 3), (datetime(2027, 1, 7, 15, tzinfo=UTC), 3)):  # fmt: skip
        clock.now = day
        await pipe.events.tick(force=True)
        assert len(_events(rec)) == expected, day


async def test_failed_delivery_is_retried(setup):
    pipe, _, rec = setup
    pipe.events.register(news("Fermi", FRMI, published=PUB, t_seen=PUB))
    rec.ok = False
    assert await pipe.events.tick(force=True) == 0
    rec.ok = True
    assert await pipe.events.tick(force=True) == 1


async def test_giant_outside_watchlist_is_not_alerted(setup):
    pipe, _, rec = setup
    pipe.events.register(news("Huge", FRMI.replace("FRMI", "HUGE"), published=PUB, t_seen=PUB))
    assert await pipe.events.tick(force=True) == 0 and rec.sent == []


async def test_filtered_news_still_feeds_the_radar(setup):
    pipe, _, _ = setup
    item = news("Fermi schedules a meeting", "Fermi Inc. (NASDAQ: FRMI) will hold a special meeting on January 20, 2027.", published=PUB, t_seen=PUB)
    assert (await pipe.process(item)).status == "FILTERED"
    assert [r["kind"] for r in pipe.db.upcoming_events(TODAY)] == ["VOTE"]


async def test_manual_event_and_sunday_agenda(setup):
    pipe, clock, rec = setup
    clock.now = datetime(2027, 1, 3, 23, 30, tzinfo=UTC)  # dimanche 18 h 30 HE
    pipe.events.cfg.events.events = [ManualEvent(symbol="FRMI", date=date(2027, 1, 6), kind="CONTRACT", title="Subvention", by=True)]
    await pipe.events.tick(force=True)
    await pipe.events.tick(force=True)
    agendas = [m["content"] for m in rec.sent if "14 prochains jours" in m.get("content", "")]
    assert len(agendas) == 1 and "≤ mer. 6 janvier — ⭐ **FRMI**" in agendas[0]
    assert len(_events(rec)) == 1 and "À VENIR" in _events(rec)[0]  # 1er message, même à J-3 : pas un « rappel »


async def test_sec_filing_exhibit_is_read(cfg):
    base = "https://www.sec.gov/Archives/edgar/data/1/000/"
    pages = {
        "company_tickers.json": '{"0": {"ticker": "FRMI", "cik_str": 1}}',
        "browse-edgar": f"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry><category term="8-K"/><title>8-K</title>
            <updated>2026-12-10T09:30:00-05:00</updated><link href="{base}x-index.htm"/><summary>Item 8.01</summary></entry></feed>""",
        "x-index.htm": '<a href="/ix?doc=/Archives/edgar/data/1/000/main.htm">8-K</a><a href="/Archives/edgar/data/1/000/ex99.htm">EX-99.1</a>',
        "main.htm": "<p>See exhibit.</p>",
        "ex99.htm": f"<p>{FRMI}</p>",
    }

    def handler(request):  # noqa: ANN001, ANN202
        return next((httpx.Response(200, text=body) for key, body in pages.items() if key in str(request.url)), httpx.Response(404))

    cfg.events = EventsFile(watchlist=["FRMI"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        pipe = Pipeline(cfg, Database(":memory:"), provider=StaticProvider({}), fx=FxRates(cfg.settings.fx, live=False), notifier=None,
                        http=http, clock=lambda: PUB + timedelta(hours=1))  # fmt: skip
        assert await pipe.events.scan_sec() == 1
    (row,) = pipe.db.upcoming_events(TODAY)
    assert (row["day"], row["kind"], row["source"]) == ("2027-01-06", "CONTRACT", "SEC EDGAR")


PDUFA = "The FDA target action date is March 15, 2027."


@pytest.mark.parametrize(
    "kind, quote, amount, cap, volume, expected",
    [
        ("REGULATORY", PDUFA, None, 1e9, 1e6, True),
        ("REGULATORY", PDUFA, None, 500e9, 1e6, False),  # géant : un produit ne change pas grand-chose
        ("REGULATORY", PDUFA, None, 100e6, 1e6, False),  # trop petite
        ("REGULATORY", PDUFA, None, 1e9, 1000, False),  # presque pas échangée
        ("REGULATORY", PDUFA, None, None, 1e6, None),  # taille inconnue : à rejuger
        ("CONTRACT", "sign", 50e6, 1e9, 1e6, True),  # 5 %
        ("CONTRACT", "sign", 10e6, 1e9, 1e6, False),
        ("CONTRACT", "sign", 2e9, 500e9, 1e6, True),  # 2 G$
        ("CONTRACT", "sign", None, 1e9, 1e6, False),
        ("VOTE", "special meeting", 900e6, 1e9, 1e6, False),
    ],
)
def test_major_threshold(cfg, kind, quote, amount, cap, volume, expected):
    md = make_market_data("X", currency="USD", market_cap=cap, daily_volume=volume)
    assert is_major(kind, quote, amount, md, 1.0, cfg.settings.events) is expected


def _hit(name, filename, file_type):  # noqa: ANN001, ANN202
    return {"_id": f"0000000001-26-000001:{filename}", "_source": {"ciks": ["0000000007"], "display_names": [name], "file_type": file_type,
            "file_date": "2026-12-10", "form": "8-K", "items": ["8.01"]}}  # fmt: skip


def test_sec_search_keeps_listed_companies_and_press_releases():
    hits = parse_search({"hits": {"hits": [
        _hit("Acme Bio, Inc.  (ACME, ACMEW)  (CIK 0000000007)", "ex99.htm", "EX-99.1"),
        _hit("Mortgage Trust 2026  (CIK 0000000008)", "a.htm", "8-K"),
        _hit("Acme Bio, Inc.  (ACME)  (CIK 0000000007)", "loan.htm", "EX-10.1"),
    ]}})  # fmt: skip
    assert [(h.ticker, h.url) for h in hits] == [("ACME", "https://www.sec.gov/Archives/edgar/data/7/000000000126000001/ex99.htm")]


async def test_postponed_date_replaces_the_old_one(setup):
    pipe, clock, rec = setup
    pipe.events.watchlist = set()
    old, new = PUB - timedelta(days=30), PUB
    pipe.events.register(news("Fermi", "Fermi Inc. (NASDAQ: FRMI) has a PDUFA target action date of January 5, 2027.", published=old, t_seen=PUB))
    pipe.events.register(news("Fermi", "Fermi Inc. (NASDAQ: FRMI) said the PDUFA target action date is now January 12, 2027.", published=new, t_seen=PUB))
    await pipe.events.tick(force=True)
    assert [r["level"] for r in pipe.db.upcoming_events(TODAY)][0] == "MINOR"
    assert all("5 janvier" not in m["embeds"][0]["description"] for m in rec.sent if m.get("embeds"))


# --------------------------------------------------------------------------- contrats sans montant
def _rss(*items):  # noqa: ANN002, ANN202
    body = "".join(f"<item><title>{t}</title><link>https://n.test/{i}</link><pubDate>{d} 08:00:00 GMT</pubDate></item>" for i, (d, t) in enumerate(items))
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{body}</channel></rss>'


def test_contract_news_keeps_real_announcements_once():
    found = parse_news(_rss(
        ("Tue, 10 Nov 2026", "BlackSky Wins Seven-Figure Contract With New Ministry of Defense - Business Wire"),
        ("Wed, 11 Nov 2026", "BlackSky Secures Defense Imagery Contract - The Defense Post"),  # reprise
        ("Mon, 05 Oct 2026", "BlackSky Reports Results, Contract Backlog Grows - Yahoo Finance"),
        ("Mon, 07 Sep 2026", "Why BlackSky Stock Jumped After Contract Wins - Barron's"),
        ("Mon, 03 Aug 2026", "Air Force awards contract to several firms including BlackSky - Site"),
        ("Mon, 06 Jul 2026", "BlackSky Selected by NASA for Imagery - BlackSky"),
    ), "blacksky")  # fmt: skip
    assert [(c.day, c.title) for c in found] == [
        ("2026-11-10", "BlackSky Wins Seven-Figure Contract With New Ministry of Defense"), ("2026-07-06", "BlackSky Selected by NASA for Imagery"),
    ]  # fmt: skip
    assert short_name("BlackSky Technology Inc.") == "blacksky"


def test_reaction_runs_from_the_day_before_to_the_day_after():
    bars = _bars([10.0] * 10 + [12.0] + [9.0] * 10)  # index 10 = 10 sept. 2026 à New York
    c = PastContract("2026-09-09", "x", "")
    measure(c, bars)
    assert c.reaction == pytest.approx(0.2) and c.after_5d == pytest.approx(-0.25)
    recent = PastContract("2026-09-21", "x", "")  # pas encore de séance après
    measure(recent, bars)
    assert recent.reaction is None and summarize([c, recent]).measured == 1


NO_AMOUNT = "Fermi Inc. (NASDAQ: FRMI) expects to sign the supply agreement with Globex by January 6, 2027."


class FakeAnalyst:
    def __init__(self, importance):  # noqa: ANN001
        self.importance, self.calls = importance, []

    async def judge_event(self, facts, text):  # noqa: ANN001, ANN201
        self.calls.append((facts, text))
        return self.importance and EventVerdict(importance=self.importance, sens="hausse", contrepartie="Globex", raison="Premier gros client.")


@pytest.mark.parametrize("importance, sent", [("majeure", 1), ("moyenne", 0), (None, 0)])
async def test_ai_decides_when_no_amount(setup, importance, sent):
    pipe, _, rec = setup
    pipe.events.watchlist, pipe.events.analyst = set(), FakeAnalyst(importance)
    pipe.events.provider._data["FRMI"].daily = [(*r[:5], 5e6) for r in pipe.events.provider._data["FRMI"].daily]
    pipe.events.register(news("Fermi", NO_AMOUNT, published=PUB, t_seen=PUB))
    assert await pipe.events.tick(force=True) == sent
    await pipe.events.tick(force=True)
    ((facts, text),) = pipe.events.analyst.calls  # un seul appel, même après un 2e passage
    assert facts["ticker"] == "FRMI" and "Globex" in text
    level = pipe.db.upcoming_events(TODAY)[0]["level"]
    assert level == {"majeure": "MAJOR", "moyenne": "MINOR", None: None}[importance]  # panne d'IA : à rejuger, pas écarté
    if sent:
        assert any("Avis de l'IA" in f["name"] and "Globex" in f["value"] for f in rec.sent[0]["embeds"][0]["fields"])


@pytest.mark.parametrize("move, expected", [(0.10, True), (0.05, False)])
def test_without_ai_past_reactions_decide(cfg, move, expected):
    history = summarize([PastContract(f"2026-0{i}-01", "x", "", reaction=r) for i, r in enumerate((move, -move, move), 1)])
    assert major_from_history(history, 0.05, cfg.settings.events) is expected
    assert major_from_history(summarize(history.contracts[:2]), 0.05, cfg.settings.events) is False  # trop peu d'annonces
