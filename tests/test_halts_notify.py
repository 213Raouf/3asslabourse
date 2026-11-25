from datetime import timedelta

import httpx
import pytest

from catalyst.market.halts import HaltRegistry, parse_halt_notice, parse_nasdaq_halts
from catalyst.models import Catalyst, EventType, Firmness, HaltInfo, HaltStatus, Listing
from catalyst.notify.discord import DiscordNotifier, build_alert_messages
from catalyst.quant.features import build_features
from catalyst.quant.score import score_event
from catalyst.store.db import Database
from conftest import NOW, PUB, make_market_data, news

NASDAQ_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:ndaq="http://www.nasdaqtrader.com/"><channel><title>Halts</title>
<item><title>VIRO</title><ndaq:HaltDate>06/10/2026</ndaq:HaltDate><ndaq:HaltTime>09:58:00</ndaq:HaltTime>
<ndaq:IssueSymbol>VIRO</ndaq:IssueSymbol><ndaq:ReasonCode>T1</ndaq:ReasonCode>
<ndaq:ResumptionTradeTime></ndaq:ResumptionTradeTime></item>
<item><title>OLDX</title><ndaq:HaltDate>06/10/2026</ndaq:HaltDate><ndaq:HaltTime>09:31:00</ndaq:HaltTime>
<ndaq:IssueSymbol>OLDX</ndaq:IssueSymbol><ndaq:ReasonCode>LUDP</ndaq:ReasonCode>
<ndaq:ResumptionTradeTime>09:36:00</ndaq:ResumptionTradeTime></item>
</channel></rss>"""


@pytest.mark.parametrize(
    "title, symbol, status",
    [
        ("CIRO Trading Halt - ABX", "ABX", "HALTED"),
        ("IIROC Trading Halt – NFR.V", "NFR.V", "HALTED"),
        ("CIRO Trade Resumption - ABX", "ABX", "RESUMED"),
        ("OCRI - Arrêt des opérations - CLR", "CLR", "HALTED"),
        ("OCRI Reprise de la négociation - CLR", "CLR", "RESUMED"),
    ],
)
def test_parse_halt_notice(title, symbol, status):
    notice = parse_halt_notice(title)
    assert notice is not None and (notice.symbol, notice.status) == (symbol, status)


def test_parse_halt_notice_ignores_regular_news():
    assert parse_halt_notice("Acier Boréal obtient un contrat de 602 M$") is None


def test_nasdaq_feed_and_registry_rules():
    current = parse_nasdaq_halts(NASDAQ_XML)
    assert set(current) == {"VIRO"} and current["VIRO"].reason == "T1"

    reg = HaltRegistry(Database(":memory:"))
    reg.update_us(current, NOW)
    nasdaq = lambda s: Listing(exchange="NASDAQ", symbol=s, yahoo_symbol=s)  # noqa: E731
    assert reg.status(nasdaq("VIRO"), NOW).status == HaltStatus.HALTED
    assert reg.status(nasdaq("AAPL"), NOW).status == HaltStatus.NOT_HALTED
    assert reg.status(Listing(exchange="NYSE", symbol="BIG", yahoo_symbol="BIG"), NOW).status == HaltStatus.UNKNOWN
    assert reg.status(nasdaq("AAPL"), NOW + timedelta(hours=1)).status == HaltStatus.UNKNOWN  # liste trop ancienne

    tsx = Listing(exchange="TSX", symbol="ABX", yahoo_symbol="ABX.TO")
    assert reg.status(tsx, NOW).status == HaltStatus.UNKNOWN  # aucun avis = inconnu, pas « non »
    reg.record_notice(parse_halt_notice("CIRO Trading Halt - ABX"), NOW - timedelta(minutes=30))
    assert reg.status(tsx, NOW).status == HaltStatus.HALTED
    reg.record_notice(parse_halt_notice("CIRO Trade Resumption - ABX"), NOW)
    assert reg.status(tsx, NOW).status == HaltStatus.NOT_HALTED


def _alert_messages(cfg):  # noqa: ANN001, ANN202
    cat = Catalyst(
        listing=Listing(exchange="TSX", symbol="ABX", yahoo_symbol="ABX.TO"),
        company="Acier Boréal inc.",
        event_type=EventType.CONTRACT_WIN,
        monetary_value=602e6,
        currency="CAD",
        value_usd=433e6,
        duration_months=36,
        firmness=Firmness.DEFINITIVE,
        flags=["CURRENCY_ASSUMED"],
    )
    feat = build_features(
        make_market_data(), t_published=PUB, now=NOW, halt=HaltInfo(status=HaltStatus.HALTED, source="CIRO"),
        fx_rate=0.72, fx_source="static", revenue_fx_rate=0.72,
    )  # fmt: skip
    score = score_event(cat, feat, cfg.thresholds, cfg.margins, cfg.settings.paper)
    item = news("Acier Boréal obtient un contrat de 602 M$ " + "x" * 300, url="https://example.com/a")
    return build_alert_messages(item, cat, feat, score, latency_seconds=42, score_id=7)


def test_alert_messages_respect_discord_limits_and_carry_prompt(cfg):
    messages = _alert_messages(cfg)
    summary, prompt = messages[0], "".join(m["content"] for m in messages[1:])
    assert "niveau A" in summary["content"] and "À REGARDER MAINTENANT" in summary["content"]
    assert len(summary["content"]) <= 2000
    embed = summary["embeds"][0]
    assert len(embed["title"]) <= 256 and len(embed["fields"]) <= 25
    assert all(len(f["value"]) <= 1024 for f in embed["fields"])
    names = [f["name"] for f in embed["fields"]]
    assert names[0].startswith("Les 4 feux") and "Qualité des données" in names
    lights = embed["fields"][0]["value"]
    assert "Capitalisation" in lights and "Halt EN COURS" in lights and "Liquidité" in lights
    assert all(len(m["content"]) <= 2000 for m in messages)
    assert "$ABX" in prompt and "rien trouvé" in prompt and "Ne donne aucune recommandation" in prompt
    assert "SEDAR+" in prompt and "dilution" in prompt


async def test_discord_notifier_retries_on_429(cfg):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, json={"retry_after": 0.01})
        return httpx.Response(200, json={"id": "1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ok, err = await DiscordNotifier("https://discord.test/webhook", client).send(_alert_messages(cfg)[:1])
    assert ok and err is None
    assert len(calls) == 2 and calls[-1].url.params["wait"] == "true"


async def test_discord_notifier_reports_http_errors(cfg):
    transport = httpx.MockTransport(lambda r: httpx.Response(400, text="bad embed"))
    async with httpx.AsyncClient(transport=transport) as client:
        ok, err = await DiscordNotifier("https://discord.test/webhook", client).send(_alert_messages(cfg)[:1])
    assert not ok and "400" in err
