import json
from types import SimpleNamespace

import pytest

from catalyst.extract.deterministic import find_listing_groups, find_money, parse, rules_extraction
from catalyst.extract.evaluate import evaluate, load_golden
from catalyst.extract.llm import EXTRACTION_SCHEMA, AnthropicExtractor
from catalyst.extract.validate import build_catalyst, check_against_market
from catalyst.models import EventType, Extraction, Firmness, Flag
from conftest import GOLDEN, PRIORITY, make_market_data, news

CONTRACT = news(
    "Acier Boréal obtient un contrat de 602 M$",
    "MONTRÉAL, le 10 juin 2026 /CNW/ - Acier Boréal inc. (TSX : ABX) annonce qu'elle s'est vu octroyer un contrat "
    "ferme d'une valeur de 602 millions de dollars sur une période de trois ans. Le chiffre d'affaires 2025 "
    "s'élevait à 310 M$.",
)


# --------------------------------------------------------------------------- règles
def test_listing_groups_separate_companies():
    groups = find_listing_groups("Quartz Inc. (NASDAQ: QTZ) and BigCo (NYSE: BIG) ... Telus (TSX: T, NYSE: TU)")
    assert [[li.yahoo_symbol for li, _ in g] for g in groups] == [["QTZ"], ["BIG"], ["T.TO", "TU"]]
    class_share = find_listing_groups("(TSX: QBR.B) (TSX Venture Exchange: ABC) (TSX-V: XYZ)")
    assert [li.yahoo_symbol for g in class_share for li, _ in g] == ["QBR-B.TO", "ABC.V", "XYZ.V"]


@pytest.mark.parametrize(
    "text, value, currency",
    [
        ("a contract of US$1.2 billion", 1.2e9, "USD"),
        ("valued at C$45.5M", 45.5e6, "CAD"),
        ("une valeur de 602 M$", 602e6, None),
        ("1,2 milliard de dollars canadiens", 1.2e9, "CAD"),
        ("45 000 000 $", 45e6, None),
        ("contrat de 12 millions $ US", 12e6, "USD"),
        ("$250,000", 250_000, None),
    ],
)
def test_money_parsing(text, value, currency):
    mentions = find_money(text)
    assert mentions, text
    assert mentions[0].value == pytest.approx(value)
    assert mentions[0].currency == currency


def test_money_ignores_numbers_without_currency_and_mid_number_matches():
    assert find_money("5,000,000 units and 38 % premium in 2026") == []


def test_parse_contract_fr():
    det = parse(CONTRACT)
    assert det.event_type == EventType.CONTRACT_WIN
    assert det.primary_money.value == 602e6  # le titre l'emporte sur les revenus (310 M$)
    assert det.duration_months == 36
    assert det.firmness == Firmness.DEFINITIVE
    assert det.company == "Acier Boréal inc."
    ext = rules_extraction(det, PRIORITY)
    assert (ext.ticker, ext.exchange) == ("ABX", "TSX")


def test_up_to_lowers_firmness_even_when_only_in_body():
    item = news("Firm X awarded US$45 million contract", "Firm X Corp. (TSXV: FX) won a contract valued at up to US$45 million.")
    assert parse(item).firmness == Firmness.FRAMEWORK_OR_UP_TO


def test_golden_set_rules_only_is_perfect():
    """Non-régression : toute modification des regex doit garder le golden set à 100 %."""
    import asyncio

    result = asyncio.run(evaluate(load_golden(GOLDEN), PRIORITY))
    assert result.failures == []
    assert result.per_field["ticker"][1] >= 10


# --------------------------------------------------------------------------- validateur
def _llm(**kw) -> Extraction:
    base = dict(ticker="ABX", exchange="TSX", company="Acier Boréal", event_type="CONTRACT_WIN", monetary_value=602e6,
                currency=None, duration_months=36, firmness="DEFINITIVE", dilution_flag=False, evidence="602 millions de dollars",
                confidence=0.9)  # fmt: skip
    base.update(kw)
    return Extraction.model_validate(base)


def _build(item, llm):  # noqa: ANN001, ANN202
    det = parse(item)
    return build_catalyst(item, det, llm, priority=PRIORITY, llm_name="fake", llm_attempted=True)


def test_llm_amount_must_be_grounded_in_text():
    cat = _build(CONTRACT, _llm(monetary_value=700e6, evidence="700 millions"))
    assert cat.monetary_value == 602e6
    assert Flag.AMOUNT_FROM_RULES in cat.flags

    no_amount = news("Société X (TSX: SXX) annonce un contrat", "Société X inc. (TSX: SXX) signe un contrat important.")
    cat = _build(no_amount, _llm(ticker="SXX", monetary_value=50e6, evidence=None))
    assert cat.monetary_value is None
    assert Flag.AMOUNT_UNGROUNDED in cat.flags


def test_llm_evidence_grounding_and_currency():
    item = news("Northfield wins contract", "Northfield Robotics Corp. (TSXV: NFR) won a contract worth US$45 million.")
    cat = _build(item, _llm(ticker="NFR", exchange="TSXV", monetary_value=45e6, currency="USD", evidence="US$45 million"))
    assert cat.monetary_value == 45e6 and cat.currency == "USD" and not cat.currency_assumed


def test_regex_ticker_wins_and_llm_ticker_must_appear_in_text():
    cat = _build(CONTRACT, _llm(ticker="ABCD"))
    assert cat.listing.symbol == "ABX" and Flag.TICKER_DISAGREE in cat.flags

    no_ticker = news("Big contract for Example Co", "Example Co signs a $10 million contract.")
    assert _build(no_ticker, _llm(ticker="EXCO", exchange="TSX")).rejected
    in_text = news("Big contract for Example Co", "Example Co (symbole EXCO) signs a $10 million contract.")
    cat = _build(in_text, _llm(ticker="EXCO", exchange="TSX", monetary_value=10e6, evidence="$10 million"))
    assert not cat.rejected and Flag.TICKER_FROM_LLM in cat.flags


def test_firmness_most_cautious_wins_and_dilution_is_or():
    cat = _build(CONTRACT, _llm(firmness="LOI_MOU", dilution_flag=True))
    assert cat.firmness == Firmness.LOI_MOU
    assert Flag.FIRMNESS_DISAGREE in cat.flags
    assert cat.dilution_flag and Flag.DILUTION in cat.flags


def test_llm_failure_is_flagged_and_rules_are_used():
    cat = _build(CONTRACT, None)
    assert Flag.LLM_FAILED in cat.flags and cat.monetary_value == 602e6


def test_market_name_check():
    cat = _build(CONTRACT, None)
    check_against_market(cat, make_market_data(long_name="Acier Boreal Inc."))
    assert Flag.TICKER_UNCERTAIN not in cat.flags
    cat = _build(CONTRACT, None)
    check_against_market(cat, make_market_data(long_name="Totally Different Mining Corp."))
    assert Flag.TICKER_UNCERTAIN in cat.flags
    cat = _build(CONTRACT, None)
    empty = make_market_data()
    empty.last_price, empty.daily = None, []
    check_against_market(cat, empty)
    assert cat.rejected and cat.reject_reason == "TICKER_NOT_FOUND"


# --------------------------------------------------------------------------- LLM (client simulé)
class _FakeMessages:
    def __init__(self, response):  # noqa: ANN001
        self.response, self.calls = response, []

    async def create(self, **kwargs):  # noqa: ANN003, ANN201
        self.calls.append(kwargs)
        return self.response


def _response(payload: dict, stop_reason: str = "end_turn"):  # noqa: ANN202
    return SimpleNamespace(stop_reason=stop_reason, content=[SimpleNamespace(type="text", text=json.dumps(payload))])


async def test_anthropic_extractor_uses_structured_output_and_parses():
    payload = _llm().model_dump(mode="json")
    fake = SimpleNamespace(messages=_FakeMessages(_response(payload)))
    extractor = AnthropicExtractor(client=fake)
    out = await extractor.extract(CONTRACT, CONTRACT.text)
    assert out.event_type == EventType.CONTRACT_WIN and out.monetary_value == 602e6
    call = fake.messages.calls[0]
    assert call["model"] == "claude-haiku-5-5"
    assert call["output_config"]["format"] == {"type": "json_schema", "schema": EXTRACTION_SCHEMA}
    assert "<press_release>" in call["messages"][0]["content"]


async def test_anthropic_extractor_handles_refusal_and_bad_json():
    refusal = SimpleNamespace(messages=_FakeMessages(_response({}, stop_reason="refusal")))
    assert await AnthropicExtractor(client=refusal).extract(CONTRACT, CONTRACT.text) is None
    bad = SimpleNamespace(
        messages=_FakeMessages(SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="{not json")]))
    )
    assert await AnthropicExtractor(client=bad).extract(CONTRACT, CONTRACT.text) is None


def test_schema_requires_every_field():
    assert set(EXTRACTION_SCHEMA["required"]) == set(EXTRACTION_SCHEMA["properties"])
    assert EXTRACTION_SCHEMA["additionalProperties"] is False


def test_definitive_supply_agreement_is_definitive_firmness():
    item = news(
        "Plantify Foods Announces US$4.5 Million Definitive Supply Agreement",
        "Toronto - Plantify Foods, Inc. (TSXV: PTFY) announces that it has signed a definitive supply agreement "
        "valued at US$4.5 million over two years.",
    )
    assert parse(item).firmness == Firmness.DEFINITIVE
