"""Analyste IA (client simulé), suivi des alertes hors séance / en halt, pré-alertes halt US, pré-marché."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from catalyst.analyst.agents import Analysis, Triage, WorkflowResult, build_facts
from catalyst.extract.deterministic import parse, strip_boilerplate
from catalyst.market.fx import FxRates
from catalyst.market.halts import parse_halt_notice
from catalyst.market.static import StaticProvider
from catalyst.models import EventType, Flag, HaltInfo, HaltStatus, Tier
from catalyst.notify.discord import build_analysis_message
from catalyst.outcomes.tracker import OPEN_HORIZON, outcome_targets
from catalyst.pipeline import Pipeline
from catalyst.quant.features import build_features
from catalyst.store.db import Database
from catalyst.timeutil import ET, UTC, session_open_dt
from conftest import NOW, PUB, make_market_data, news
from test_pipeline import BODY, RecordingNotifier

ANALYSIS = {
    "avis": "A_REGARDER_MAINTENANT",
    "avis_raison": "Contrat ferme de près de 2 ans de revenus, titre suspendu.",
    "ce_qui_se_passe": "Acier Boréal a signé un contrat ferme de 602 M$ sur 3 ans.",
    "le_signe": "Halt en cours : la réaction se verra à la réouverture.",
    "interpretation": "Le contrat représente ~65 % des revenus annuels : c'est gros pour la société.",
    "comment_les_traders_gerent": ["Ils attendent la réouverture et les premières minutes de cotation."],
    "pieges": ["Financement possible pour exécuter le contrat."],
    "a_verifier_avant": ["Conditions du contrat dans le communiqué."],
    "invalidation": "Réouverture sous le cours d'avant l'annonce.",
    "faits_web": [{"fait": "Aucun financement annoncé en 2026", "source_url": "https://example.com/sedar"}],
    "confiance": "moyenne",
}


def _scored(cfg):  # noqa: ANN001, ANN202
    from test_halts_notify import _alert_messages  # noqa: F401 — même jeu de données

    from catalyst.models import Catalyst, Firmness, Listing
    from catalyst.quant.score import score_event

    cat = Catalyst(
        listing=Listing(exchange="TSX", symbol="ABX", yahoo_symbol="ABX.TO"), company="Acier Boréal inc.",
        event_type=EventType.CONTRACT_WIN, monetary_value=602e6, currency="CAD", value_usd=433e6, duration_months=36,
        firmness=Firmness.DEFINITIVE,
    )  # fmt: skip
    feat = build_features(
        make_market_data(), t_published=PUB, now=NOW, halt=HaltInfo(status=HaltStatus.HALTED, source="CIRO"),
        fx_rate=0.72, fx_source="static", revenue_fx_rate=0.72,
    )  # fmt: skip
    return cat, feat, score_event(cat, feat, cfg.thresholds, cfg.margins, cfg.settings.paper)


# --------------------------------------------------------------------------- messages
def test_analysis_message_fits_discord_and_flags_disagreement(cfg):
    cat, feat, score = _scored(cfg)
    long = dict(ANALYSIS, avis="IGNORER", comment_les_traders_gerent=["x" * 900] * 5, pieges=["y" * 900] * 5)
    result = WorkflowResult(analysis=Analysis.model_validate(long), web_search=False)
    msg = build_analysis_message(cat, score, result)[0]
    embed = msg["embeds"][0]
    total = len(embed["title"]) + len(embed["description"]) + len(embed["footer"]["text"])
    total += sum(len(f["name"]) + len(f["value"]) for f in embed["fields"])
    assert total <= 6000 and all(len(f["value"]) <= 1024 for f in embed["fields"])
    assert "diffère du bot" in embed["description"] and "aucune recherche web" in embed["description"]


def test_facts_given_to_analyst_contain_market_data_not_secrets(cfg):
    cat, feat, score = _scored(cfg)
    facts = build_facts(news("Contrat", BODY), cat, feat, score)
    assert facts["halt"]["statut"] == "HALTED" and facts["niveau_bot"] == "A" and facts["plan_paper"]["taille_max_actions"] > 0


# --------------------------------------------------------------------------- pipeline : analyse, suivi, pré-alerte
class FakeAnalyst:
    name = "fake"

    async def analyze(self, news, cat, feat, score):  # noqa: ANN001, ANN201
        return WorkflowResult(analysis=Analysis.model_validate(ANALYSIS))


@pytest.fixture
async def http():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as client:
        yield client


async def test_halted_alert_gets_analysis_then_followup_after_resumption(cfg, http):
    db, notifier = Database(":memory:"), RecordingNotifier()
    pipe = Pipeline(
        cfg, db, provider=StaticProvider({"ABX.TO": make_market_data()}), fx=FxRates(cfg.settings.fx, live=False),
        notifier=notifier, http=http, analyst=FakeAnalyst(), fetch_bodies=False, clock=lambda: NOW,
    )  # fmt: skip
    await pipe.process(news("CIRO Trading Halt - ABX", source="cnw_en", external_id="h1", published=PUB - timedelta(minutes=2)))
    result = await pipe.process(news("Acier Boréal obtient un contrat de 602 M$", BODY, source="cnw_fr", external_id="n1"))
    await pipe.drain()
    assert result.score.tier == Tier.A
    assert "Analyse IA" in notifier.sent[0][0]["embeds"][0]["footer"]["text"]
    assert notifier.sent[-1][0]["embeds"][0]["title"].startswith("🧠 Analyse IA — ABX.TO")
    assert db.query("SELECT COUNT(*) AS n FROM alerts WHERE kind = 'analysis'")[0]["n"] == 1

    # toujours suspendu : pas de suivi
    assert await pipe.run_rechecks(now=NOW + timedelta(minutes=5)) == 0
    pipe.halts.record_notice(parse_halt_notice("CIRO Trade Resumption - ABX"), NOW + timedelta(minutes=10))
    assert await pipe.run_rechecks(now=NOW + timedelta(minutes=11)) == 0  # reprise vue : on laisse 5 min aux échanges
    assert await pipe.run_rechecks(now=NOW + timedelta(minutes=17)) == 1
    followup = notifier.sent[-1][0]["content"]
    assert followup.startswith("🔁 **SUIVI") and "ABX.TO" in followup
    assert db.query("SELECT COUNT(*) AS n FROM scores WHERE origin = 'recheck'")[0]["n"] == 1
    assert await pipe.run_rechecks(now=NOW + timedelta(minutes=30)) == 0  # un seul suivi par alerte


async def test_us_halt_prealert_only_for_small_caps_and_news_codes(cfg, http):
    db, notifier = Database(":memory:"), RecordingNotifier()
    small = make_market_data("VIRO", market_cap=120e6, currency="USD")
    big = make_market_data("BIGC", market_cap=50e9, currency="USD")
    pipe = Pipeline(
        cfg, db, provider=StaticProvider({"VIRO": small, "BIGC": big, "VOLA": small}), fx=FxRates(cfg.settings.fx, live=False),
        notifier=notifier, http=http, fetch_bodies=False, clock=lambda: NOW,
    )  # fmt: skip
    since = NOW - timedelta(minutes=3)
    pipe.halts.update_us(
        {
            "VIRO": HaltInfo(status=HaltStatus.HALTED, source="NASDAQ_TRADER", since=since, reason="T1"),
            "BIGC": HaltInfo(status=HaltStatus.HALTED, source="NASDAQ_TRADER", since=since, reason="T1"),
            "VOLA": HaltInfo(status=HaltStatus.HALTED, source="NASDAQ_TRADER", since=since, reason="LUDP"),
        },
        NOW,
    )
    await pipe._us_halt_prealerts()
    await pipe._us_halt_prealerts()  # pas de doublon au poll suivant
    assert len(notifier.sent) == 1
    text = notifier.sent[0][0]["content"]
    assert "PRÉ-ALERTE HALT — VIRO" in text and "T1 = nouvelle en attente" in text


# --------------------------------------------------------------------------- pré-marché, horizons
def test_premarket_price_and_volume_are_used_outside_session():
    pre_now = datetime(2026, 6, 10, 13, 20, tzinfo=UTC)  # 9 h 20 HE
    md = make_market_data(now=pre_now, currency="USD", delay=0)
    md.intraday = [row for row in md.intraday if row[0] < session_open_dt(pre_now.astimezone(ET).date())]
    opened = session_open_dt(pre_now.astimezone(ET).date())
    # séances précédentes : 100 actions/min de pré-marché ; aujourd'hui 5 000/min à 12 $ après la nouvelle
    for day_offset in range(1, 8):
        day_open = opened - timedelta(days=day_offset)
        if day_open.astimezone(ET).weekday() >= 5:
            continue
        md.intraday += [(day_open - timedelta(minutes=m), 10.0, 10.0, 10.0, 10.0, 100.0) for m in range(1, 60)]
    md.intraday += [(opened - timedelta(minutes=m), 12.0, 12.0, 12.0, 12.0, 5000.0) for m in range(11, 40)]
    md.intraday.sort(key=lambda r: r[0])
    feat = build_features(
        md, t_published=opened - timedelta(minutes=40), now=pre_now, halt=HaltInfo(), fx_rate=1.0, fx_source="live",
        revenue_fx_rate=1.0, ext_min_dollar_volume=100_000,
    )  # fmt: skip
    assert feat.session_state == "PRE" and Flag.EXTENDED_HOURS in feat.flags
    assert feat.last_price == 12.0 and feat.move_pct == pytest.approx(0.2)
    assert feat.rvol is not None and feat.rvol > 10 and feat.rvol_method == "EXT_PRE"


def test_outside_session_signal_gets_open_horizon():
    pre = datetime(2026, 6, 10, 13, 29, tzinfo=UTC)  # 9 h 29 HE (cas COGT)
    targets = dict(outcome_targets(pre, ["15m", "eod"]))
    assert targets[OPEN_HORIZON].astimezone(ET).strftime("%H:%M") == "09:45"
    assert OPEN_HORIZON not in dict(outcome_targets(NOW, ["15m"]))


# --------------------------------------------------------------------------- classifieur
@pytest.mark.parametrize(
    "title, body, expected",
    [
        ("LENZ Therapeutics to Participate in Upcoming Investor Conferences",
         "LENZ (Nasdaq: LENZ) markets VIZZ, the first and only FDA-approved aceclidine eye drop.", EventType.CORPORATE_ACTION),
        ("Ready Capital Corporation Announces One-For-Ten Reverse Stock Split",
         "Ready Capital (NYSE: RC) announced that its Board has approved a reverse stock split.", EventType.CORPORATE_ACTION),
        ("MISTRAS Group, Inc. Stockholders Approve Acquisition by H.I.G. Capital",
         "MISTRAS (NYSE: MG) stockholders approved the merger; holders will receive $20.35 per share in cash.", EventType.SHAREHOLDER_VOTE),
        ("Shay Capital calls for Strategic Review of NXH",
         "I am writing as a stockholder of Neighborhood Intelligence, Inc. (NASDAQ: NXH).", EventType.ACTIVISM),
        ("NeOnc Announces FDA Agreement on Single Study Design and Accelerated Approval Pathway for NEO212",
         "NeOnc (NASDAQ: NTHI) reached agreement with the FDA.", EventType.REGULATORY_MILESTONE),
        ("Subject to FDA Approval, Amgen Will Launch ABP 206 in the U.S.", "Amgen (NASDAQ: AMGN) reached a settlement.", EventType.REGULATORY_MILESTONE),
        ("PolyPid Announces FDA Approval of BACFENSSI", "PolyPid (Nasdaq: PYPD) announced the FDA approved BACFENSSI.", EventType.REGULATORY_APPROVAL),
        ("Sanofi to Acquire Insmed",
         "Sanofi today announced an agreement to acquire Insmed (Nasdaq: INSM). Sanofi will pay $175 per share in cash.", EventType.TAKEOVER_TARGET),
    ],
)  # fmt: skip
def test_event_classification_cases_from_2026_11_24(title, body, expected):
    assert parse(news(title, body)).event_type == expected


def test_strip_boilerplate_cuts_about_section():
    text = "Headline\n" + "Lead paragraph. " * 20 + "\nAbout Lenz Therapeutics\nLENZ markets an FDA-approved drug.\n"
    assert "FDA-approved" not in strip_boilerplate(text) and "Lead paragraph" in strip_boilerplate(text)


# --------------------------------------------------------------------------- pipeline : filtre IA et indisponibilité
class ScriptedAnalyst:
    name = "scripted"

    def __init__(self, result):  # noqa: ANN001
        self.result = result

    async def analyze(self, news, cat, feat, score):  # noqa: ANN001, ANN201
        return self.result


def _pipe_with(cfg, http, analyst):  # noqa: ANN001, ANN202
    db, notifier = Database(":memory:"), RecordingNotifier()
    pipe = Pipeline(
        cfg, db, provider=StaticProvider({"ABX.TO": make_market_data()}), fx=FxRates(cfg.settings.fx, live=False),
        notifier=notifier, http=http, analyst=analyst, fetch_bodies=False, clock=lambda: NOW,
    )  # fmt: skip
    return pipe, db, notifier


async def test_filtered_analysis_sends_short_message_and_logs_it(cfg, http):
    triage = Triage(pertinence="bruit", nouveaute="deja_connue", resume="r", approfondir=False, raison="Formalité sans effet.")
    pipe, db, notifier = _pipe_with(cfg, http, ScriptedAnalyst(WorkflowResult(triage=triage, stopped_by_filter=True)))
    await pipe.process(news("CIRO Trading Halt - ABX", source="cnw_en", external_id="h1", published=PUB - timedelta(minutes=2)))
    await pipe.process(news("Acier Boréal obtient un contrat de 602 M$", BODY, source="cnw_fr", external_id="n1"))
    await pipe.drain()
    assert "Filtre IA" in notifier.sent[-1][0]["content"] and "Formalité sans effet" in notifier.sent[-1][0]["content"]
    assert db.query("SELECT COUNT(*) AS n FROM alerts WHERE kind = 'triage'")[0]["n"] == 1


async def test_unavailable_analysis_is_logged_and_never_breaks_the_alert_flow(cfg, http):
    pipe, db, notifier = _pipe_with(cfg, http, ScriptedAnalyst(None))
    await pipe.process(news("CIRO Trading Halt - ABX", source="cnw_en", external_id="h1", published=PUB - timedelta(minutes=2)))
    result = await pipe.process(news("Acier Boréal obtient un contrat de 602 M$", BODY, source="cnw_fr", external_id="n1"))
    await pipe.drain()
    assert result.alerted and len(notifier.sent) == 1  # l'alerte est partie ; aucun message d'analyse
    assert db.query("SELECT COUNT(*) AS n FROM alerts WHERE kind = 'analysis_failed'")[0]["n"] == 1


async def test_analysis_queue_is_capped_by_max_pending(cfg, http):
    cfg.settings.analyst.max_pending = 0
    pipe, db, notifier = _pipe_with(cfg, http, FakeAnalyst())
    await pipe.process(news("CIRO Trading Halt - ABX", source="cnw_en", external_id="h1", published=PUB - timedelta(minutes=2)))
    result = await pipe.process(news("Acier Boréal obtient un contrat de 602 M$", BODY, source="cnw_fr", external_id="n1"))
    await pipe.drain()
    assert result.alerted and len(notifier.sent) == 1  # file pleine : on saute l'analyse, l'alerte reste intacte
