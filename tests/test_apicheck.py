import httpx

from catalyst.apicheck import check_apis
from catalyst.config import FeedConfig, SourcesConfig

RSS = '<?xml version="1.0"?><rss><channel><item><title>News</title><link>https://x.test/1</link></item></channel></rss>'


async def test_gone_is_an_error_but_blocked_is_only_a_warning(cfg, monkeypatch):
    def refused(url):  # noqa: ANN001, ANN202
        raise OSError("connexion refusée")

    monkeypatch.setattr("catalyst.apicheck.connect", refused)
    answers = {"news.google": (200, RSS), "good": (200, RSS), "gone": (404, ""), "blocked": (403, ""), "html": (200, "<html>nouveau site</html>"), "tickers": (200, '{"0": {}}'),
               "search-index": (500, ""), "chart": (200, '{"autre": 1}'), "alpaca": (401, "")}  # fmt: skip
    cfg.sources = SourcesConfig(feeds=[FeedConfig(name=n, url=f"https://x.test/{n}") for n in ("good", "gone", "blocked", "html")])

    def handler(request):  # noqa: ANN001, ANN202
        code, text = next(v for k, v in answers.items() if k in str(request.url))
        return httpx.Response(code, text=text)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        states = {s.name: s.state for s in await check_apis(cfg, http)}
    assert states == {"good": "OK", "gone": "GONE", "blocked": "UNSURE", "html": "GONE", "google_actualites": "OK", "sec_tickers": "OK", "sec_recherche": "UNSURE", "yahoo_cours": "GONE", "alpaca_demo": "OK", "benzinga_direct": "UNSURE"}
