"""Fournisseur yfinance (gratuit, non officiel).

Limites connues, affichées dans les alertes via les drapeaux de qualité :
- cotations canadiennes probablement retardées (~15 min) ;
- barres 1 minute disponibles seulement sur ~7 jours ;
- revenus et capitalisation parfois absents pour les petites capitalisations.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import datetime

from catalyst.config import MarketConfig
from catalyst.models import MarketData
from catalyst.timeutil import UTC, utcnow

log = logging.getLogger(__name__)


def _num(value) -> float | None:  # noqa: ANN001
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def frame_to_rows(df) -> list[tuple[datetime, float, float, float, float, float]]:  # noqa: ANN001
    rows = []
    if df is None or getattr(df, "empty", True):
        return rows
    for ts, row in df.iterrows():
        o, h, l, c, v = (_num(row.get(k)) for k in ("Open", "High", "Low", "Close", "Volume"))  # noqa: E741
        if None in (o, h, l, c):
            continue
        t = ts.to_pydatetime()
        t = t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)
        rows.append((t, o, h, l, c, v or 0.0))
    return rows


def _history_with_retry(ticker, attempts: int = 3, pause: float = 1.5, **kwargs):  # noqa: ANN001, ANN202
    """yfinance renvoie parfois un DataFrame vide de façon transitoire (« possibly delisted ») : on réessaie."""
    df = None
    for i in range(attempts):
        try:
            df = ticker.history(**kwargs)
        except Exception:
            if i == attempts - 1:
                raise
            df = None
        if df is not None and not getattr(df, "empty", True):
            return df
        if i < attempts - 1:
            time.sleep(pause)
    return df


class YFinanceProvider:
    name = "yfinance"

    def __init__(self, market_cfg: MarketConfig, daily_period: str = "1y", intraday_period: str = "5d"):
        self.cfg = market_cfg
        self.daily_period = daily_period
        self.intraday_period = intraday_period

    def fetch(self, symbol: str) -> MarketData:
        import yfinance as yf

        md = MarketData(
            symbol=symbol, provider=self.name, fetched_at=utcnow(), delay_minutes=self.cfg.delay_for(symbol)
        )
        ticker = yf.Ticker(symbol)
        try:
            md.daily = frame_to_rows(
                _history_with_retry(
                    ticker, period=self.daily_period, interval="1d", auto_adjust=False, actions=False
                )
            )
        except Exception as exc:  # yfinance lève des exceptions très variées
            md.errors.append(f"daily: {exc!r}")
        try:
            # Titres illiquides (juniors TSXV/CSE) : aucune barre 1 min sur 5 jours est normal. Si le cours
            # journalier est là, un seul essai suffit (inutile de réessayer 3 fois pour rien).
            md.intraday = frame_to_rows(
                _history_with_retry(
                    ticker,
                    attempts=1 if md.daily else 3,
                    period=self.intraday_period,
                    interval="1m",
                    auto_adjust=False,
                    actions=False,
                    # Pré-marché (4 h – 9 h 30) et après-marché (16 h – 20 h) inclus : sinon le bot est aveugle
                    # aux nouvelles publiées hors séance (COGT à 9 h 27, AMGN / MG après 16 h).
                    prepost=True,
                )
            )
        except Exception as exc:
            md.errors.append(f"intraday: {exc!r}")

        try:
            fast = ticker.fast_info
        except Exception as exc:
            fast = None
            md.errors.append(f"fast_info: {exc!r}")

        def fast_get(key: str):  # noqa: ANN202 — chaque champ peut échouer séparément (appel réseau)
            if fast is None:
                return None
            try:
                return fast.get(key)
            except Exception as exc:
                md.errors.append(f"fast_info[{key}]: {exc!r}")
                return None

        md.last_price = _num(fast_get("lastPrice"))
        md.prev_close = _num(fast_get("previousClose"))
        md.market_cap = _num(fast_get("marketCap"))
        md.quote_currency = fast_get("currency")
        md.shares_outstanding = _num(fast_get("shares"))
        md.day_volume = _num(fast_get("lastVolume"))

        try:
            info = ticker.info or {}
        except Exception as exc:
            info = {}
            md.errors.append(f"info: {exc!r}")
        md.long_name = info.get("longName")
        md.short_name = info.get("shortName")
        md.sector = info.get("sector")
        md.industry = info.get("industry")
        md.revenue_ttm = _num(info.get("totalRevenue"))
        md.financial_currency = info.get("financialCurrency")
        md.quote_currency = md.quote_currency or info.get("currency")
        md.market_cap = md.market_cap or _num(info.get("marketCap"))
        md.last_price = md.last_price or _num(info.get("regularMarketPrice"))
        md.prev_close = md.prev_close or _num(info.get("regularMarketPreviousClose"))
        md.shares_outstanding = md.shares_outstanding or _num(info.get("sharesOutstanding"))
        if (ts := info.get("regularMarketTime")) is not None:
            try:
                md.quote_time = datetime.fromtimestamp(int(ts), tz=UTC)
            except (TypeError, ValueError, OSError):
                pass

        if md.intraday:
            last_bar = md.intraday[-1]
            md.quote_time = md.quote_time or last_bar[0]
            md.last_price = md.last_price or last_bar[4]
        elif md.daily and md.last_price is None:
            md.last_price = md.daily[-1][4]
        if md.errors:
            log.info("yfinance %s : %s", symbol, "; ".join(md.errors))
        return md


_CA_SUFFIX_RANK = {".V": 0, ".TO": 1, ".CN": 2, ".NE": 3}


def resolve_canadian_symbol(symbol: str) -> str | None:
    """Sigle d'un avis CIRO (« CBI », « ALTR.P ») -> symbole Yahoo (« CBI.V », « ALTR-P.V »), via la recherche Yahoo."""
    import yfinance as yf

    base = symbol.upper()
    try:
        quotes = yf.Search(base, max_results=8, news_count=0).quotes or []
    except Exception as exc:  # recherche non officielle : un échec ne doit rien casser
        log.info("recherche Yahoo %s indisponible : %r", base, exc)
        quotes = []
    candidates = []
    for q in quotes:
        sym = str(q.get("symbol") or "").upper()
        for suffix, rank in _CA_SUFFIX_RANK.items():
            if sym.endswith(suffix) and sym[: -len(suffix)].replace("-", ".") == base:
                candidates.append((rank, sym))
    return min(candidates)[1] if candidates else None
