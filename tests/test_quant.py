from datetime import timedelta

import pytest

from catalyst.models import (
    Bar,
    Catalyst,
    EventType,
    Firmness,
    Flag,
    HaltInfo,
    HaltStatus,
    Listing,
    PricedIn,
    Tier,
)
from catalyst.quant.atr import wilder_atr
from catalyst.quant.features import build_features
from catalyst.quant.materiality import compute_materiality, ramp_log
from catalyst.quant.rvol import compute_rvol, expected_fraction
from catalyst.quant.score import score_event
from conftest import NOW, PUB, make_market_data

HALTED = HaltInfo(status=HaltStatus.HALTED, source="CIRO")
UNKNOWN = HaltInfo()


def features(md=None, halt=UNKNOWN, now=NOW, pub=PUB):  # noqa: ANN001, ANN201
    md = md or make_market_data()
    return build_features(md, t_published=pub, now=now, halt=halt, fx_rate=0.72, fx_source="live", revenue_fx_rate=0.72)


def contract(**kw) -> Catalyst:
    base = dict(
        listing=Listing(exchange="TSX", symbol="ABX", yahoo_symbol="ABX.TO"),
        company="Acier Boréal inc.",
        event_type=EventType.CONTRACT_WIN,
        monetary_value=602e6,
        currency="CAD",
        value_usd=602e6 * 0.72,
        duration_months=36,
        firmness=Firmness.DEFINITIVE,
    )
    base.update(kw)
    return Catalyst(**base)


def test_wilder_atr_constant_range_and_minimum_length():
    bars = [Bar(NOW + timedelta(days=i), 10, 10.2, 9.8, 10, 1) for i in range(20)]
    assert wilder_atr(bars, 14) == pytest.approx(0.4)
    assert wilder_atr(bars[:14], 14) is None


def test_ramp_log_bounds():
    assert ramp_log(0.01, 0.05, 0.5) == 0
    assert ramp_log(0.5, 0.05, 0.5) == 1
    assert ramp_log(0.158, 0.05, 0.5) == pytest.approx(0.5, abs=0.01)


def test_features_pre_news_reference_atr_adv_and_flags():
    f = features()
    assert f.atr == pytest.approx(0.4)
    assert f.ref_method == "INTRADAY" and f.ref_price == 10.0
    assert f.adv20_shares == 200_000 and f.adv20_usd == pytest.approx(200_000 * 10 * 0.72)
    assert f.market_cap_usd == pytest.approx(400e6 * 0.72)
    assert Flag.PRICE_DELAYED in f.flags and Flag.HALT_UNKNOWN in f.flags
    assert f.session_state == "OPEN"


def test_rvol_profile_and_default_curve():
    md = make_market_data(today_minute_volume=3000)
    f = features(md)
    assert f.rvol == pytest.approx(6.0) and f.rvol_method.startswith("PROFILE")
    sparse = make_market_data(intraday_sessions=0, today_minute_volume=3000)
    rvol, method = compute_rvol(sparse.intraday_bars(), NOW, 200_000, delay_minutes=15)
    assert method == "DEFAULT_CURVE" and rvol > 1
    assert expected_fraction(390) == 1.0 and 0 < expected_fraction(45) < 0.22


def test_rvol_not_computed_outside_session_or_during_halt():
    evening = NOW.replace(hour=23)
    assert compute_rvol(make_market_data().intraday_bars(), evening, 200_000)[0] is None
    assert features(make_market_data(today_minute_volume=3000), halt=HALTED).rvol is None


def test_materiality_contract_components():
    f = features()
    m = compute_materiality(contract(), f, *_cfgs())
    assert m.has_monetary_model
    assert m.components["revenue_ratio"] == pytest.approx((602e6 / 3) / 310e6)
    assert m.components["mcap_ratio"] == pytest.approx(602 / 400)
    assert m.score > 0.9
    loi = compute_materiality(contract(firmness=Firmness.LOI_MOU), f, *_cfgs())
    assert loi.score == pytest.approx(m.score * 0.4)
    no_duration = compute_materiality(contract(duration_months=None), f, *_cfgs())
    assert no_duration.score < m.score
    diluted = compute_materiality(contract(dilution_flag=True), f, *_cfgs())
    assert diluted.score == pytest.approx(m.score * 0.4)


def test_materiality_ten_year_contract_is_smaller_than_one_year():
    f = features()
    one = compute_materiality(contract(monetary_value=60e6, value_usd=60e6 * 0.72, duration_months=12), f, *_cfgs())
    ten = compute_materiality(contract(monetary_value=60e6, value_usd=60e6 * 0.72, duration_months=120), f, *_cfgs())
    assert ten.score < one.score


def test_takeover_premium_and_priced_in_spread(cfg):
    f = features(make_market_data(base=1.50, daily_range=0.06, pub_time=PUB, post_price=2.08))
    cat = contract(event_type=EventType.TAKEOVER_TARGET, offer_price_per_share=2.10, offer_currency="CAD", offer_price_quote_ccy=2.10)
    s = score_event(cat, f, cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert s.components["premium"] == pytest.approx(0.4)
    assert s.priced_in == PricedIn.PRICED_IN  # cote déjà à < 3 % du prix d'offre
    assert s.tier == Tier.C


def test_tier_a_when_halted_and_fresh(cfg):
    s = score_event(contract(), features(halt=HALTED), cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert s.tier == Tier.A and s.priced_in == PricedIn.FRESH and s.activity_confirmed
    assert s.reasons == []
    assert s.risk.stop == pytest.approx(10 - 1.5 * 0.4)
    assert s.risk.max_shares == int(100 / (0.6 * 0.72))


def test_tier_b_without_activity_and_reasons(cfg):
    s = score_event(contract(), features(), cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert s.tier == Tier.B
    assert any("réaction non confirmée" in r for r in s.reasons)


def test_tier_a_with_high_rvol(cfg):
    f = features(make_market_data(today_minute_volume=3000))
    assert score_event(contract(), f, cfg.thresholds, cfg.margins, cfg.settings.paper).tier == Tier.A


@pytest.mark.parametrize("post_price, expected", [(10.0, PricedIn.FRESH), (10.4, PricedIn.PARTIAL), (11.0, PricedIn.PRICED_IN)])
def test_priced_in_in_atr_units(cfg, post_price, expected):
    f = features(make_market_data(pub_time=PUB, post_price=post_price))
    assert score_event(contract(), f, cfg.thresholds, cfg.margins, cfg.settings.paper).priced_in == expected


def test_severe_flag_and_low_liquidity_block_a(cfg):
    f = features(halt=HALTED)
    uncertain = contract(flags=[Flag.TICKER_UNCERTAIN])
    s = score_event(uncertain, f, cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert s.tier == Tier.B and any("donnée critique douteuse" in r for r in s.reasons)
    illiquid = features(make_market_data(daily_volume=1_000), halt=HALTED)
    s = score_event(contract(), illiquid, cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert s.tier == Tier.C and Flag.LIQUIDITY_LOW in s.flags


def test_no_monetary_model_is_capped_at_b(cfg):
    review = contract(event_type=EventType.STRATEGIC_REVIEW, monetary_value=None, value_usd=None)
    cfg.thresholds.materiality.event_priors[EventType.STRATEGIC_REVIEW] = 0.95
    s = score_event(review, features(halt=HALTED), cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert s.tier == Tier.B and Flag.NO_MONETARY_MODEL in s.flags


def test_approval_on_halted_small_cap_is_big_but_not_sure(cfg):
    """Cas PYPD : approbation FDA + halt T1 + petite cap sans revenus = grosse nouvelle, FRAÎCHE, mais pas « sûre ».

    Avant le 27/11 ce cas était un niveau A ; PYPD a fini à -3,9 % le jour même et -20,8 % le lendemain (vente sur la
    nouvelle). Le niveau A est désormais réservé au profil SÛR : l'approbation reste une alerte B « probable »."""
    approval = contract(event_type=EventType.REGULATORY_APPROVAL, monetary_value=None, value_usd=None)
    f = features(make_market_data(market_cap=160e6, revenue=None), halt=HALTED)
    s = score_event(approval, f, cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert Flag.PRE_REVENUE in s.flags and s.materiality >= 0.6
    assert s.priced_in == PricedIn.FRESH and s.activity_confirmed
    assert s.tier == Tier.B and s.profile == "PROBABLE" and "certitude seulement moyenne" in s.reasons[0]


def test_mega_cap_approval_is_scaled_down(cfg):
    """Cas AMGN : la même nouvelle sur une méga-cap ne fait presque rien bouger."""
    approval = contract(event_type=EventType.REGULATORY_APPROVAL, monetary_value=None, value_usd=None)
    f = features(make_market_data(market_cap=300e9, revenue=30e9, currency="USD"), halt=HALTED)
    s = score_event(approval, f, cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert Flag.LARGE_CAP in s.flags and s.tier == Tier.C


def test_shareholder_vote_on_known_deal_is_priced_in(cfg):
    """Cas MG : vote sur un rachat à 20,35 $ alors que le titre cote 20,26 $ : arbitrage terminé."""
    f = features(make_market_data(base=20.26, daily_range=0.2, currency="USD"))
    vote = contract(event_type=EventType.SHAREHOLDER_VOTE, monetary_value=None, value_usd=None,
                    offer_price_per_share=20.35, offer_currency="USD", offer_price_quote_ccy=20.35)
    s = score_event(vote, f, cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert s.components["spread_remaining"] == pytest.approx(20.35 / 20.26 - 1)
    assert s.priced_in == PricedIn.PRICED_IN and s.tier == Tier.C


def test_financing_is_never_alerted(cfg):
    fin = contract(event_type=EventType.FINANCING, dilution_flag=True, flags=[Flag.DILUTION])
    s = score_event(fin, features(halt=HALTED), cfg.thresholds, cfg.margins, cfg.settings.paper)
    assert s.materiality == 0 and s.tier == Tier.C


def _cfgs():  # noqa: ANN202
    from catalyst.config import load_config
    from conftest import REPO

    c = load_config(REPO / "config")
    return c.thresholds.materiality, c.margins
