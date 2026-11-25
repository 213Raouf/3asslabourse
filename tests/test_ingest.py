from datetime import timedelta

from catalyst.config import FeedConfig, KeywordConfig
from catalyst.ingest.dedupe import Deduplicator
from catalyst.ingest.html import html_to_text
from catalyst.ingest.keywords import KeywordFilter
from catalyst.ingest.rss import parse_feed
from catalyst.store.db import Database
from catalyst.textutil import title_hash
from conftest import NOW, news

RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Test</title>
<item><title>Acier Bor&#233;al obtient un contrat de 602 M$</title>
<link>https://example.com/a</link><guid>id-a</guid>
<pubDate>Wed, 10 Jun 2026 14:00:00 GMT</pubDate>
<description>&lt;p&gt;MONTR&#201;AL &lt;b&gt;(TSX : ABX)&lt;/b&gt; annonce un contrat.&lt;/p&gt;</description></item>
<item><title>Second item</title><link>https://example.com/b</link></item>
</channel></rss>"""


def test_parse_feed_extracts_items_with_utc_time_and_plain_summary():
    items = parse_feed(FeedConfig(name="cnw_fr", url="x"), RSS, NOW)
    assert len(items) == 2
    first = items[0]
    assert first.title == "Acier Boréal obtient un contrat de 602 M$"
    assert first.external_id == "id-a"
    assert first.t_published.isoformat() == "2026-06-10T14:00:00+00:00"
    assert "<" not in first.summary and "(TSX : ABX)" in first.summary
    assert items[1].t_published is None


def test_html_to_text_keeps_paragraphs_and_drops_scripts_and_nav():
    html = "<html><nav><p>Menu</p></nav><script>var x=1;</script><p>Line&nbsp;one</p><li>Point</li><div>loose</div></html>"
    assert html_to_text(html, paragraphs_only=True) == "Line one\nPoint"


def test_keywords_trigger_dilution_and_exclusion_with_accents():
    kf = KeywordFilter(
        KeywordConfig(triggers=["contrat", "acquisition", "approbation"], dilution=["placement prive"], exclude=["class action"])
    )
    assert kf.match("ACIER BORÉAL OBTIENT DES CONTRATS").passed
    assert kf.match("Approbation de Santé Canada").triggers == ["approbation"]
    spam = kf.match("ROSEN LAW FIRM reminds investors of class action over acquisition")
    assert not spam.passed and spam.excluded == ["class action"]
    assert kf.match("Placement privé de 5 M$ et acquisition").dilution == ["placement prive"]
    assert not kf.match("Quarterly dividend declared").passed


def test_dedupe_same_feed_cross_feed_and_distinct_companies():
    db = Database(":memory:")
    dd = Deduplicator(db)
    first = news("Acier Boréal obtient un contrat de 602 M$", source="cnw_fr", external_id="1", url="https://a/1")
    first_id = db.insert_news(first, title_hash(first.title), "SCORED")

    assert dd.already_seen(first)
    reprint = news("Acier Boreal obtient un contrat de 602 M$ !", source="globenewswire", external_id="g-9")
    assert not dd.already_seen(reprint)
    assert dd.find_duplicate(reprint, NOW) == first_id

    other_a = news("XYZ Corporation announces third quarter 2026 results", source="s", external_id="x")
    db.insert_news(other_a, title_hash(other_a.title), "FILTERED")
    other_b = news("ABC Corporation announces third quarter 2026 results", source="s", external_id="y")
    assert dd.find_duplicate(other_b, NOW) is None
    # hors fenêtre de 24 h : plus considéré comme doublon
    assert dd.find_duplicate(reprint, NOW + timedelta(days=2)) is None


def test_impersonate_feed_rejects_antibot_html_and_accepts_rss(monkeypatch):
    import asyncio

    import httpx

    from catalyst.ingest.rss import FeedPoller

    class Resp:
        def __init__(self, content, status=200):
            self.content, self.status_code, self.headers = content, status, {}

        def raise_for_status(self):
            pass

    class FakeSession:
        def __init__(self, content):
            self.content = content

        async def get(self, *a, **k):
            return Resp(self.content, 202 if b"<html" in self.content else 200)

    feed = FeedConfig(name="newsfile_x", url="https://feeds.example/x", impersonate=True)

    async def run(content):
        poller = FeedPoller(httpx.AsyncClient())
        poller._browser = FakeSession(content)
        return poller, await poller.poll(feed)

    poller, items = asyncio.run(run(b"<!DOCTYPE html><html><body>challenge</body></html>"))
    assert items == [] and "newsfile_x" in poller.last_error
    poller, items = asyncio.run(run(RSS))
    assert len(items) == 2 and "newsfile_x" not in poller.last_error


def test_issuer_bid_buyback_is_excluded_even_when_exchange_approval_matches_trigger():
    from catalyst.config import load_config

    kf = KeywordFilter(load_config("config").keywords)
    ncib = (
        "Torex Resources Announces Renewal of Normal Course Issuer Bid\n"
        "announces that it has received approval from the Toronto Stock Exchange of its notice of intention"
    )
    assert not kf.match(ncib).passed
    assert kf.match("Torex Resources announces approval of its mine permit").passed


def test_httpx_feed_304_is_not_an_error():
    import asyncio

    import httpx

    from catalyst.ingest.rss import FeedPoller

    def handler(request):
        return httpx.Response(304)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            poller = FeedPoller(client)
            items = await poller.poll(FeedConfig(name="f", url="https://x.test/rss"))
            return items, poller.last_error

    items, errors = asyncio.run(run())
    assert items == [] and errors == {}
