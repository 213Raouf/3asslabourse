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
