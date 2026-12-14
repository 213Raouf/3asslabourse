"""Construit les MarketFeatures (mesures stockées, donc rejouables) à partir des données brutes.

Point clé : la volatilité (ATR) et la liquidité (ADV) sont mesurées AVANT la publication,
pour ne pas être contaminées par la réaction à la nouvelle elle-même.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from catalyst.models import Bar, Flag, HaltInfo, HaltStatus, MarketData, MarketFeatures
from catalyst.quant.atr import wilder_atr
from catalyst.quant.rvol import compute_extended, compute_rvol
from catalyst.timeutil import SESSION_MINUTES, et_date, market_of, minutes_since_open, session_close_dt, session_state

ONE_MINUTE = timedelta(minutes=1)


def pre_news_daily(daily: list[Bar], t_ref: datetime) -> list[Bar]:
    """Séances entièrement terminées avant `t_ref`."""
    return [b for b in daily if session_close_dt(et_date(b.t)) <= t_ref]


def reference_price(intraday: list[Bar], daily_pre: list[Bar], t_ref: datetime) -> tuple[float | None, datetime | None, str | None]:
    """Dernier cours connu AVANT la publication (le cours « non perturbé »)."""
    before = [b for b in intraday if b.t + ONE_MINUTE <= t_ref]
    if before:
        last = before[-1]
        if t_ref - last.t <= timedelta(days=4):
            return last.c, last.t + ONE_MINUTE, "INTRADAY"
    if daily_pre:
        last = daily_pre[-1]
        return last.c, session_close_dt(et_date(last.t)), "PREV_CLOSE"
    return None, None, None


def average_daily_volume(daily_pre: list[Bar], n: int = 20) -> tuple[float | None, float | None]:
    """(ADV en actions, ADV en valeur dans la devise de cotation) sur n séances."""
    window = daily_pre[-n:]
    if not window:
        return None, None
    shares = sum(b.v for b in window) / len(window)
    value = sum(b.v * b.c for b in window) / len(window)
    return shares, value


def build_features(
    md: MarketData,
    *,
    t_published: datetime | None,
    now: datetime,
    halt: HaltInfo,
    fx_rate: float | None,
    fx_source: str,
    revenue_fx_rate: float | None,
    atr_period: int = 14,
    rvol_min_minutes: float = 5,
    rvol_min_sessions: int = 3,
    ext_min_dollar_volume: float = 250_000,
) -> MarketFeatures:
    f = MarketFeatures(
        symbol=md.symbol,
        provider=md.provider,
        computed_at=now,
        quote_currency=md.quote_currency,
        fx_to_usd=fx_rate,
        last_price=md.last_price,
        prev_close=md.prev_close,
        quote_time=md.quote_time,
        sector=md.sector,
        long_name=md.long_name or md.short_name,
        halt=halt,
        delay_minutes=md.delay_minutes,
    )
    if fx_rate is None:
        f.add_flag(Flag.FX_MISSING)
    elif fx_source == "static":
        f.add_flag(Flag.FX_STATIC)
    if md.delay_minutes > 0:
        f.add_flag(Flag.PRICE_DELAYED)
    if md.last_price is None:
        f.add_flag(Flag.PRICE_MISSING)
    if halt.status == HaltStatus.UNKNOWN:
        f.add_flag(Flag.HALT_UNKNOWN)

    t_ref = t_published or now
    daily = md.daily_bars()
    intraday = md.intraday_bars()
    daily_pre = pre_news_daily(daily, t_ref)
    if not intraday:
        f.add_flag(Flag.INTRADAY_MISSING)

    # Capitalisation et revenus en USD
    if md.market_cap and fx_rate:
        f.market_cap_usd = md.market_cap * fx_rate
    else:
        f.add_flag(Flag.MCAP_MISSING)
    if md.revenue_ttm and md.revenue_ttm > 0 and revenue_fx_rate:
        f.revenue_ttm_usd = md.revenue_ttm * revenue_fx_rate
    else:
        f.add_flag(Flag.REVENUE_MISSING)

    # Volatilité et liquidité pré-annonce
    f.atr = wilder_atr(daily_pre, atr_period)
    # Titre sans échange (barres plates, volume 0) : ATR ≈ 0 => stop collé à l'entrée et taille démesurée.
    # Une volatilité < 0,1 % du cours n'est pas une mesure exploitable : on la traite comme manquante.
    if f.atr is not None and daily_pre and f.atr < 0.001 * daily_pre[-1].c:
        f.atr = None
    if f.atr is None:
        f.add_flag(Flag.ATR_MISSING)
    f.adv20_shares, adv_value = average_daily_volume(daily_pre)
    if adv_value is not None and fx_rate:
        f.adv20_usd = adv_value * fx_rate
    else:
        f.add_flag(Flag.ADV_MISSING)
    if daily_pre:
        f.high_52w = max(b.h for b in daily_pre[-252:])

    # Hors séance : le dernier prix utile est celui du pré/post-marché, pas la clôture de la veille
    market = market_of(md.symbol)  # jours fériés et séances écourtées propres à chaque marché (US ≠ Canada)
    f.session_state, f.minutes_since_open = session_state(now, market)
    ext_rvol, ext_dollars = None, 0.0
    if f.session_state in ("PRE", "POST") and intraday:
        f.ext_price, f.ext_volume, ext_rvol, ext_dollars = compute_extended(
            intraday, now - timedelta(minutes=md.delay_minutes), f.session_state, min_sessions=rvol_min_sessions
        )
        if f.ext_price is not None:
            f.last_price = f.ext_price
            f.add_flag(Flag.EXTENDED_HOURS)

    # Cours de référence et mouvement depuis la publication
    f.ref_price, f.ref_time, f.ref_method = reference_price(intraday, daily_pre, t_ref)
    if f.ref_method == "PREV_CLOSE":
        f.add_flag(Flag.REF_FROM_PREV_CLOSE)
    if f.last_price and f.ref_price:
        f.move_pct = f.last_price / f.ref_price - 1
        if f.atr:
            f.move_atr = (f.last_price - f.ref_price) / f.atr
    if f.atr and f.last_price:
        f.atr_pct = f.atr / f.last_price
    if f.high_52w and f.last_price:
        f.pct_from_52w_high = f.last_price / f.high_52w - 1

    # Séance, fraîcheur de la cotation, RVOL
    if f.session_state != "OPEN":
        f.add_flag(Flag.OUTSIDE_SESSION)
    elif md.quote_time is not None:
        staleness = (now - md.quote_time).total_seconds() / 60 - md.delay_minutes
        if staleness > 15:
            f.add_flag(Flag.STALE_QUOTE)
    if halt.status != HaltStatus.HALTED:
        if f.session_state == "OPEN":
            # RVOL de séance : uniquement les barres de la séance régulière (le pré-marché fausserait la comparaison)
            regular = [b for b in intraday if 0 <= minutes_since_open(b.t) < SESSION_MINUTES]
            f.rvol, f.rvol_method = compute_rvol(
                regular,
                now,
                f.adv20_shares,
                delay_minutes=md.delay_minutes,
                min_minutes=rvol_min_minutes,
                min_sessions=rvol_min_sessions,
                market=market,
            )
            if f.rvol_method == "DEFAULT_CURVE":
                f.add_flag(Flag.RVOL_DEFAULT_CURVE)
        elif ext_rvol is not None and ext_dollars >= ext_min_dollar_volume:
            # Pré/post-marché : volume comparé à la même fenêtre des séances précédentes, s'il y a assez de $ échangés
            f.rvol, f.rvol_method = ext_rvol, f"EXT_{f.session_state}"
    return f
