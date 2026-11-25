"""Workflow à 3 agents : filtre, recherche, analyste, repli de fournisseur, modes dégradés. Backends simulés, aucun réseau."""

import json
from types import SimpleNamespace

import pytest

from catalyst.analyst.agents import ANALYSIS_SCHEMA, AnalystWorkflow, WorkflowResult
from catalyst.analyst.backends import AnthropicBackend, GeminiBackend, LLMResult, Source
from catalyst.analyst.dossier import gather_dossier, load_history, summarize_fundamentals
from catalyst.analyst.gateway import ErrorKind, Gateway, LLMCallError
from catalyst.config import RetryConfig
from catalyst.models import Catalyst, EventType, Firmness, HaltInfo, HaltStatus, Listing, Tier
from catalyst.notify.discord import build_triage_message
from catalyst.quant.features import build_features
from catalyst.quant.score import score_event
from catalyst.store.db import Database
from conftest import NOW, PUB, make_market_data, news
from test_analyst_followup import ANALYSIS
from test_analyst_gateway import FakeTime

TRIAGE_OK = {
    "pertinence": "haute", "nouveaute": "surprise", "resume": "Contrat ferme de 602 M$", "faits_cles": ["602 M$ sur 3 ans"],
    "a_ignorer": [], "questions_recherche": ["Un financement est-il prévu ?"], "approfondir": True, "raison": "Gros contrat pour la taille.",
}  # fmt: skip
TRIAGE_NOISE = dict(TRIAGE_OK, pertinence="bruit", approfondir=False, questions_recherche=[], raison="Formalité sans effet.")


class FakeBackend:
    """Backend scripté : `script[role]` = liste de réponses (str JSON / LLMResult) ou d'exceptions, consommée dans l'ordre."""

    def __init__(self, name: str, *, search: bool = False, script: dict | None = None):
        self.name, self.supports_search = name, search
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.calls: list[dict] = []
        self.adapt_results: list[bool] = []

    def model_for(self, role: str) -> str:
        return f"{self.name}-{role}"

    def adapt_to_error(self, error_message: str) -> bool:
        return self.adapt_results.pop(0) if self.adapt_results else False

    async def generate(self, role, *, system, user, schema=None, search=False, max_tokens=8000):  # noqa: ANN001, ANN201
        self.calls.append({"role": role, "user": user, "schema": schema, "search": search})
        item = self.script[role].pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, LLMResult):
            return item
        return LLMResult(text=item if isinstance(item, str) else json.dumps(item), model=self.model_for(role))


def make_workflow(cfg, backends, *, t: FakeTime | None = None, fetcher=None) -> AnalystWorkflow:
    t = t or FakeTime()
    retry = RetryConfig(max_attempts=3, base_delay_seconds=2.0)
    providers = [
        (b, Gateway(b.name, requests_per_minute=0, max_concurrency=1, retry=retry, clock=t.clock, sleep=t.sleep, rng=lambda: 0.0))
        for b in backends
    ]  # fmt: skip
    fetcher = fetcher or (lambda symbol: {"info": {"totalCash": 15.5e6, "netIncomeToCommon": -29.8e6}, "news": []})
    return AnalystWorkflow(cfg.settings.analyst, providers, Database(":memory:"), dossier_fetcher=fetcher)


def case(cfg, *, tier_a: bool = True):  # noqa: ANN001, ANN201
    cat = Catalyst(
        listing=Listing(exchange="TSX", symbol="ABX", yahoo_symbol="ABX.TO"), company="Acier Boréal inc.",
        event_type=EventType.CONTRACT_WIN, monetary_value=602e6, currency="CAD", value_usd=433e6, duration_months=36,
        firmness=Firmness.DEFINITIVE,
    )  # fmt: skip
    halt = HaltInfo(status=HaltStatus.HALTED, source="CIRO") if tier_a else HaltInfo()
    feat = build_features(make_market_data(), t_published=PUB, now=NOW, halt=halt, fx_rate=0.72, fx_source="static", revenue_fx_rate=0.72)
    score = score_event(cat, feat, cfg.thresholds, cfg.margins, cfg.settings.paper)
    item = news("Acier Boréal obtient un contrat de 602 M$", "Acier Boréal inc. (TSX: ABX) a obtenu un contrat ferme.\n" * 3)
    item.db_id = 1
    return item, cat, feat, score


# --------------------------------------------------------------------------- workflow
async def test_full_workflow_routes_research_to_the_provider_that_can_search(cfg):
    gemini = FakeBackend("gemini", script={"triage": [TRIAGE_OK], "analyst": [ANALYSIS]})
    claude = FakeBackend("anthropic", search=True, script={"research": [LLMResult(
        text="Q : financement ? → R : aucun en cours. https://sec.gov/x", model="claude-research",
        sources=[Source("SEC", "https://sec.gov/x")], searched=True)]})  # fmt: skip
    result = await make_workflow(cfg, [gemini, claude]).analyze(*case(cfg))
    assert result.analysis and result.triage and result.web_search and result.research.sources[0].url == "https://sec.gov/x"
    assert [(s.role, s.provider, s.ok) for s in result.stages] == [("triage", "gemini", True), ("research", "anthropic", True), ("analyst", "gemini", True)]
    assert claude.calls[0]["search"] is True and gemini.calls[0]["search"] is False
    assert "aucun en cours" in gemini.calls[1]["user"] and "FILTRE (agent 1)" in gemini.calls[1]["user"]  # le tri et la recherche nourrissent l'analyste
    assert "autonomie_mois" in gemini.calls[1]["user"]  # le dossier (autonomie calculée en code) aussi
    assert gemini.calls[1]["schema"] is ANALYSIS_SCHEMA


async def test_filter_stops_noise_on_tier_b_after_a_single_call(cfg):
    gemini = FakeBackend("gemini", script={"triage": [TRIAGE_NOISE]})
    item, cat, feat, score = case(cfg, tier_a=False)
    assert score.tier == Tier.B
    result = await make_workflow(cfg, [gemini]).analyze(item, cat, feat, score)
    assert result.stopped_by_filter and result.analysis is None and len(gemini.calls) == 1  # économie : 1 appel au lieu de 2-3
    msg = build_triage_message(cat, score, result)[0]["content"]
    assert "pas d'analyse approfondie" in msg and "Formalité sans effet" in msg


async def test_filter_never_cuts_a_tier_a_alert(cfg):
    gemini = FakeBackend("gemini", script={"triage": [TRIAGE_NOISE], "analyst": [ANALYSIS]})
    item, cat, feat, score = case(cfg, tier_a=True)
    assert score.tier == Tier.A
    result = await make_workflow(cfg, [gemini]).analyze(item, cat, feat, score)
    assert result.analysis is not None and not result.stopped_by_filter and len(gemini.calls) == 2


async def test_gemini_only_degrades_honestly_without_web_search(cfg):
    gemini = FakeBackend("gemini", script={"triage": [TRIAGE_OK], "analyst": [ANALYSIS]})
    result = await make_workflow(cfg, [gemini]).analyze(*case(cfg))
    assert result.analysis and not result.web_search and result.research is None
    assert len(gemini.calls) == 2  # filtre + analyste : 2 appels seulement sur le plan gratuit
    assert "RECHERCHE WEB : non effectuée" in gemini.calls[1]["user"]
    assert any("recherche web non effectuée" in n for n in result.dossier_notes)


async def test_daily_quota_on_primary_falls_back_to_secondary_for_that_stage(cfg):
    quota = LLMCallError(ErrorKind.DAILY_QUOTA, "RPD", status=429)
    gemini = FakeBackend("gemini", script={"triage": [TRIAGE_OK], "analyst": [quota]})
    claude = FakeBackend("anthropic", script={"analyst": [ANALYSIS]})
    wf = make_workflow(cfg, [gemini, claude])
    result = await wf.analyze(*case(cfg))
    assert result.analysis is not None
    assert [(s.role, s.provider, s.ok) for s in result.stages if s.role == "analyst"] == [("analyst", "gemini", False), ("analyst", "anthropic", True)]
    assert not wf.providers[0][1].available  # Gemini est mis de côté jusqu'à la remise à zéro du quota


async def test_per_minute_limit_waits_and_retries_instead_of_failing(cfg):
    t = FakeTime()
    limit = LLMCallError(ErrorKind.RATE_LIMIT, "quota", status=429, retry_after=34.0)
    gemini = FakeBackend("gemini", script={"triage": [limit, TRIAGE_OK], "analyst": [limit, ANALYSIS]})
    result = await make_workflow(cfg, [gemini], t=t).analyze(*case(cfg))
    assert result.analysis is not None and [s.ok for s in result.stages] == [True, True]
    assert len(gemini.calls) == 4 and t.sleeps == [pytest.approx(35.0), pytest.approx(35.0)]  # il a attendu, il n'a pas planté


async def test_failed_filter_does_not_block_the_analysis(cfg):
    gemini = FakeBackend("gemini", script={"triage": ["pas du json du tout"], "analyst": [ANALYSIS]})
    result = await make_workflow(cfg, [gemini]).analyze(*case(cfg, tier_a=False))
    assert result.triage is None and result.analysis is not None
    assert [(s.role, s.ok) for s in result.stages] == [("triage", False), ("analyst", True)]


async def test_analyst_failure_everywhere_returns_none_without_raising(cfg):
    down = LLMCallError(ErrorKind.OVERLOADED, "503", status=503)
    gemini = FakeBackend("gemini", script={"analyst": [down, down, down]})
    wf = make_workflow(cfg, [gemini])
    wf.cfg = wf.cfg.model_copy(update={"triage": False, "research": False})
    assert await wf.analyze(*case(cfg)) is None  # le bot n'envoie simplement pas d'analyse ; l'alerte, elle, est déjà partie


async def test_bad_request_adaptation_retries_once_on_same_backend(cfg):
    bad = LLMCallError(ErrorKind.BAD_REQUEST, "thinking level not supported", status=400)
    gemini = FakeBackend("gemini", script={"triage": [bad, TRIAGE_OK], "analyst": [ANALYSIS]})
    gemini.adapt_results = [True]
    result = await make_workflow(cfg, [gemini]).analyze(*case(cfg))
    assert result.triage is not None and len(gemini.calls) == 3


async def test_invalid_key_disables_gemini_and_uses_claude(cfg):
    auth = LLMCallError(ErrorKind.AUTH, "API key not valid", status=400)
    gemini = FakeBackend("gemini", script={"triage": [auth]})
    claude = FakeBackend("anthropic", script={"triage": [TRIAGE_OK], "analyst": [ANALYSIS]})
    wf = make_workflow(cfg, [gemini, claude])
    result = await wf.analyze(*case(cfg))
    assert result.analysis and {s.provider for s in result.stages if s.ok} == {"anthropic"}
    assert len(gemini.calls) == 1  # un seul essai avec une mauvaise clé, pas de répétition


# --------------------------------------------------------------------------- dossier
def test_runway_is_computed_in_code_from_cash_and_burn():
    pypd, _ = summarize_fundamentals({"totalCash": 15_499_000, "totalDebt": 1_257_000, "netIncomeToCommon": -29_804_000})
    assert pypd["autonomie_mois"] == pytest.approx(6.2) and "perte nette" in pypd["base_consommation"]
    cogt, _ = summarize_fundamentals({"totalCash": 791_134_016, "operatingCashflow": -324_046_016, "netIncomeToCommon": -407e6})
    assert cogt["autonomie_mois"] == pytest.approx(29.3) and "exploitation" in cogt["base_consommation"]
    profitable, notes = summarize_fundamentals({"totalCash": 5e9, "operatingCashflow": 2e9, "netIncomeToCommon": 1e9})
    assert "autonomie_mois" not in profitable and any("non calculable" in n for n in notes)


async def test_dossier_never_raises_and_lists_what_is_missing():
    def broken(symbol):  # noqa: ANN001, ANN202
        raise RuntimeError("yahoo down")

    dossier = await gather_dossier(Database(":memory:"), "ABX.TO", 1, NOW, fetcher=broken)
    assert dossier.fundamentals == {} and any("indisponibles" in n for n in dossier.notes)


def test_history_lists_previous_releases_of_the_same_company_only():
    db = Database(":memory:")
    cat = Catalyst(listing=Listing(exchange="TSX", symbol="ABX", yahoo_symbol="ABX.TO"), event_type=EventType.FINANCING)
    other = Catalyst(listing=Listing(exchange="TSX", symbol="ZZZ", yahoo_symbol="ZZZ.TO"), event_type=EventType.CONTRACT_WIN)
    for i, (title, c) in enumerate([("ABX closes bought deal", cat), ("ZZZ wins contract", other), ("ABX announces ATM", cat)], 1):
        item = news(title, "x", external_id=f"id{i}")
        nid = db.insert_news(item, f"h{i}", "NEW")
        db.insert_catalyst(nid, c, {}, NOW)
    history = load_history(db, "ABX.TO", None, NOW)
    assert sorted(h["titre"] for h in history) == ["ABX announces ATM", "ABX closes bought deal"]
    assert all(h["type"] == "FINANCING" for h in history)


# --------------------------------------------------------------------------- backends (clients simulés)
class FakeGeminiClient:
    def __init__(self, response=None, error=None):
        self.calls: list[dict] = []
        self._response, self._error = response, error
        outer = self

        class Models:
            async def generate_content(self, *, model, contents, config):  # noqa: ANN001, ANN201
                outer.calls.append({"model": model, "contents": contents, "config": config})
                if outer._error:
                    raise outer._error
                return outer._response

        self.aio = SimpleNamespace(models=Models())


def gemini_response(text='{"ok": true}', finish="STOP", chunks=None):
    grounding = SimpleNamespace(grounding_chunks=chunks) if chunks is not None else None
    return SimpleNamespace(text=text, prompt_feedback=None, candidates=[SimpleNamespace(finish_reason=finish, grounding_metadata=grounding)])


async def test_gemini_backend_request_shape_free_tier(cfg):
    client = FakeGeminiClient(gemini_response())
    backend = GeminiBackend(cfg.settings.analyst, "key", client=client)
    result = await backend.generate("analyst", system="sys", user="usr", schema=ANALYSIS_SCHEMA, max_tokens=500)
    call = client.calls[0]
    config = call["config"]
    assert call["model"] == "gemini-3.6-flash" and result.text == '{"ok": true}'
    assert config.response_mime_type == "application/json" and config.tools is None  # pas de recherche Google sur le plan gratuit
    assert "additionalProperties" not in json.dumps(config.response_json_schema) and config.max_output_tokens == 500
    assert config.thinking_config.thinking_level.value == "MEDIUM" and config.system_instruction == "sys"
    assert backend.supports_search is False


async def test_gemini_backend_search_only_when_enabled_and_returns_sources(cfg):
    cfg.settings.analyst.gemini.google_search = True
    chunks = [SimpleNamespace(web=SimpleNamespace(uri="https://sec.gov/a", title="SEC", domain="sec.gov"))]
    client = FakeGeminiClient(gemini_response(text="réponse", chunks=chunks))
    backend = GeminiBackend(cfg.settings.analyst, "key", client=client)
    result = await backend.generate("research", system="s", user="u", search=True)
    assert client.calls[0]["config"].tools and result.searched and result.sources == [Source("SEC", "https://sec.gov/a")]


async def test_gemini_backend_maps_real_sdk_errors_to_normalized_kinds(cfg):
    from google.genai import errors

    detail = {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED", "details": [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "21s"}]}}  # fmt: skip
    backend = GeminiBackend(cfg.settings.analyst, "key", client=FakeGeminiClient(error=errors.ClientError(429, detail)))
    with pytest.raises(LLMCallError) as exc:
        await backend.generate("triage", system="s", user="u")
    assert exc.value.kind == ErrorKind.RATE_LIMIT and exc.value.retry_after == 21.0


async def test_gemini_empty_and_blocked_responses(cfg):
    backend = GeminiBackend(cfg.settings.analyst, "key", client=FakeGeminiClient(gemini_response(text="", finish="SAFETY")))
    with pytest.raises(LLMCallError) as exc:
        await backend.generate("triage", system="s", user="u")
    assert exc.value.kind == ErrorKind.BLOCKED
    backend = GeminiBackend(cfg.settings.analyst, "key", client=FakeGeminiClient(gemini_response(text="", finish="STOP")))
    with pytest.raises(LLMCallError) as exc:
        await backend.generate("triage", system="s", user="u")
    assert exc.value.kind == ErrorKind.EMPTY  # réessayable : parfois transitoire


async def test_gemini_adapts_to_rejected_schema_by_describing_it_in_the_prompt(cfg):
    client = FakeGeminiClient(gemini_response())
    backend = GeminiBackend(cfg.settings.analyst, "key", client=client)
    assert backend.adapt_to_error("Invalid JSON payload: response_json_schema is not supported") is True
    await backend.generate("analyst", system="s", user="usr", schema=ANALYSIS_SCHEMA)
    config = client.calls[0]["config"]
    assert config.response_json_schema is None and "objet JSON valide" in client.calls[0]["contents"]
    assert backend.adapt_to_error("something else entirely") is False


class FakeAnthropic:
    def __init__(self, *responses):
        self.calls: list[dict] = []
        outer, queue = self, list(responses)

        class Messages:
            async def create(self, **kwargs):  # noqa: ANN003, ANN201
                outer.calls.append(kwargs)
                return queue.pop(0)

        self.beta = SimpleNamespace(messages=Messages())


def claude_response(stop, *blocks):
    return SimpleNamespace(stop_reason=stop, content=list(blocks), model="claude-x")


async def test_anthropic_backend_search_pause_turn_and_sources(cfg):
    text = SimpleNamespace(type="text", text="résultat", citations=[SimpleNamespace(url="https://a.com", title="A")])
    found = SimpleNamespace(type="web_search_tool_result", content=[SimpleNamespace(url="https://b.com", title="B")])
    client = FakeAnthropic(claude_response("pause_turn", found), claude_response("end_turn", text))
    backend = AnthropicBackend(cfg.settings.analyst, client=client)
    result = await backend.generate("research", system="s", user="u", search=True)
    assert len(client.calls) == 2 and client.calls[0]["tools"][0]["type"] == "web_search_20260209"
    assert {s.url for s in result.sources} == {"https://a.com", "https://b.com"} and result.searched
    assert client.calls[0]["fallbacks"] == "default"  # repli serveur en cas de refus (Opus)


async def test_anthropic_haiku_triage_uses_schema_without_fallbacks(cfg):
    ok = SimpleNamespace(type="text", text='{"ok": true}', citations=None)
    client = FakeAnthropic(claude_response("end_turn", ok))
    backend = AnthropicBackend(cfg.settings.analyst, client=client)
    await backend.generate("triage", system="s", user="u", schema=ANALYSIS_SCHEMA)
    call = client.calls[0]
    assert call["model"] == "claude-haiku-5-5" and "fallbacks" not in call and "tools" not in call
    assert call["output_config"]["format"]["type"] == "json_schema" and call["output_config"]["effort"] == "low"


def test_workflow_result_models_used_is_deduplicated():
    from catalyst.analyst.agents import StageLog

    result = WorkflowResult(stages=[StageLog(role="triage", provider="gemini", model="m1", ok=True), StageLog(role="analyst", provider="gemini", model="m1", ok=True),
                                    StageLog(role="research", provider="x", model="m2", ok=False)])  # fmt: skip
    assert result.models_used() == "gemini:m1"
