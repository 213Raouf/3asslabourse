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
from concurrent.futures import ThreadPoolExecutor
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
    if df is None or getattr(df, "empty", True):
        return []
    # Par colonnes : `iterrows` crée un objet par ligne (0,1 s pour 5 jours de barres 1 min)
    times = [t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC) for t in df.index.to_pydatetime()]
    columns = [[_num(v) for v in df[k].tolist()] if k in df else [None] * len(times) for k in ("Open", "High", "Low", "Close", "Volume")]
    return [(t, o, h, lo, c, v or 0.0) for t, o, h, lo, c, v in zip(times, *columns) if None not in (o, h, lo, c)]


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
        # Trois lectures indépendantes en même temps (un objet Ticker chacune) : l'attente est celle de la plus lente, pas la somme.
        with ThreadPoolExecutor(max_workers=3) as pool:
            daily = pool.submit(lambda: frame_to_rows(_history_with_retry(
                yf.Ticker(symbol), period=self.daily_period, interval="1d", auto_adjust=False, actions=False,
            )))  # fmt: skip
            # Pré-marché (4 h – 9 h 30) et après-marché (16 h – 20 h) inclus : sinon le bot est aveugle aux nouvelles publiées
            # hors séance (COGT à 9 h 27, AMGN / MG après 16 h). Un seul essai : titres illiquides (juniors TSXV/CSE) sans
            # aucune barre 1 min sur 5 jours = normal ; nouvel essai plus bas si le cours journalier manque aussi.
            minutes = dict(period=self.intraday_period, interval="1m", auto_adjust=False, actions=False, prepost=True)
            intraday = pool.submit(lambda: frame_to_rows(_history_with_retry(yf.Ticker(symbol), attempts=1, **minutes)))
            profile = pool.submit(lambda: yf.Ticker(symbol).info or {})
            info: dict = {}
            for name, future in (("daily", daily), ("intraday", intraday), ("info", profile)):
                try:
                    value = future.result()
                except Exception as exc:  # yfinance lève des exceptions très variées
                    md.errors.append(f"{name}: {exc!r}")
                    continue
                if name == "info":
                    info = value
                else:
                    setattr(md, name, value)
        if not md.daily and not md.intraday:
            try:
                md.intraday = frame_to_rows(_history_with_retry(yf.Ticker(symbol), attempts=2, **minutes))
            except Exception as exc:
                md.errors.append(f"intraday: {exc!r}")

        fast = yf.Ticker(symbol)

        def get(key: str, fast_key: str):  # noqa: ANN202 — `fast_info` refait ses propres appels : seulement pour un champ manquant
            if (value := info.get(key)) is not None:
                return value
            try:
                return fast.fast_info.get(fast_key)
            except Exception as exc:
                md.errors.append(f"fast_info[{fast_key}]: {exc!r}")
                return None

        md.last_price = _num(get("regularMarketPrice", "lastPrice"))
        md.prev_close = _num(get("regularMarketPreviousClose", "previousClose"))
        md.market_cap = _num(get("marketCap", "marketCap"))
        md.quote_currency = get("currency", "currency")
        md.shares_outstanding = _num(get("sharesOutstanding", "shares"))
        md.day_volume = _num(get("regularMarketVolume", "lastVolume"))
        md.long_name = info.get("longName")
        md.short_name = info.get("shortName")
        md.sector = info.get("sector")
        md.industry = info.get("industry")
        md.revenue_ttm = _num(info.get("totalRevenue"))
        md.financial_currency = info.get("financialCurrency")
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

    def quote(self, symbol: str) -> float | None:
        import yfinance as yf

        try:
            ticker = yf.Ticker(symbol)
            ticker.history(period="1d", interval="1m")
            return _num((ticker.history_metadata or {}).get("regularMarketPrice"))
        except Exception as exc:
            log.info("cours %s indisponible : %r", symbol, exc)
            return None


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
