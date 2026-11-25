"""Dossier de données remis aux agents : collecté par du CODE (aucun appel LLM, donc aucun quota consommé).

Il apporte ce que le communiqué et les cours ne disent pas :
- l'autonomie financière (trésorerie vs dette vs consommation annuelle de trésorerie) : une petite biotech qui vient d'être
  approuvée et qui n'a que 6 mois de trésorerie va très probablement émettre des actions ;
- l'historique récent de la société dans NOTRE base (annonces précédentes, financements déjà annoncés) ;
- les titres récents de la presse financière (yfinance).
Chaque élément manquant est listé dans `notes` pour que les agents ne devinent rien.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from catalyst.store.db import Database
from catalyst.timeutil import iso

log = logging.getLogger(__name__)

HISTORY_DAYS = 120
HISTORY_LIMIT = 12
HEADLINES_LIMIT = 6

Fetcher = Callable[[str], dict]


@dataclass
class Dossier:
    fundamentals: dict[str, Any] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)
    headlines: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "fondamentaux": self.fundamentals,
            "annonces_precedentes_dans_notre_base": self.history,
            "titres_presse_recents": self.headlines,
            "donnees_manquantes": self.notes,
        }


def yfinance_fetch(symbol: str) -> dict:
    """Appel bloquant (exécuté dans un thread) : champs de `Ticker.info` utiles + titres récents."""
    import yfinance as yf

    ticker = yf.Ticker(symbol)
    out: dict[str, Any] = {"info": {}, "news": []}
    try:
        info = ticker.info or {}
    except Exception as exc:  # noqa: BLE001
        out["info_error"] = repr(exc)
        info = {}
    keys = (
        "totalCash", "totalDebt", "operatingCashflow", "freeCashflow", "netIncomeToCommon", "totalRevenue", "marketCap",
        "sharesOutstanding", "floatShares", "shortPercentOfFloat", "heldPercentInsiders", "heldPercentInstitutions",
        "targetMeanPrice", "numberOfAnalystOpinions", "recommendationKey", "financialCurrency",
    )  # fmt: skip
    out["info"] = {k: info.get(k) for k in keys}
    try:
        for item in (ticker.news or [])[:HEADLINES_LIMIT]:
            content = item.get("content", item) if isinstance(item, dict) else {}
            title = content.get("title")
            if title:
                provider = content.get("provider") or {}
                out["news"].append(
                    {"titre": title, "date": content.get("pubDate") or content.get("displayTime"), "source": provider.get("displayName")}
                )
    except Exception as exc:  # noqa: BLE001
        out["news_error"] = repr(exc)
    return out


def _round(value: Any, digits: int = 1) -> Any:
    return round(value, digits) if isinstance(value, (int, float)) else None


def summarize_fundamentals(info: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Chiffres bruts + autonomie calculée EN CODE (le modèle ne fait pas l'arithmétique)."""
    notes: list[str] = []
    cash, debt = info.get("totalCash"), info.get("totalDebt")
    op_cf, net_income = info.get("operatingCashflow"), info.get("netIncomeToCommon")
    burn, burn_basis = None, None
    if isinstance(op_cf, (int, float)) and op_cf < 0:
        burn, burn_basis = -op_cf, "flux de trésorerie d'exploitation (12 derniers mois)"
    elif isinstance(net_income, (int, float)) and net_income < 0:
        burn, burn_basis = -net_income, "perte nette (12 derniers mois, approximation)"
    runway = None
    if isinstance(cash, (int, float)) and burn:
        runway = cash / burn * 12
    elif cash is None:
        notes.append("trésorerie inconnue")
    fundamentals = {
        "tresorerie_usd": cash,
        "dette_usd": debt,
        "consommation_annuelle_usd": burn,
        "base_consommation": burn_basis,
        "autonomie_mois": _round(runway),
        "resultat_net_12m_usd": net_income,
        "revenus_12m_usd": info.get("totalRevenue"),
        "actions_en_circulation": info.get("sharesOutstanding"),
        "flottant": info.get("floatShares"),
        "vente_a_decouvert_pct_flottant": _round(info.get("shortPercentOfFloat") * 100) if info.get("shortPercentOfFloat") else None,
        "detenu_par_inities_pct": _round(info.get("heldPercentInsiders") * 100) if info.get("heldPercentInsiders") else None,
        "detenu_par_institutions_pct": _round(info.get("heldPercentInstitutions") * 100) if info.get("heldPercentInstitutions") else None,
        "objectif_cours_moyen_analystes": info.get("targetMeanPrice"),
        "nombre_analystes": info.get("numberOfAnalystOpinions"),
        "recommandation_consensus": info.get("recommendationKey"),
    }
    fundamentals = {k: v for k, v in fundamentals.items() if v is not None}
    if runway is None and burn is None and cash is not None:
        notes.append("consommation de trésorerie inconnue ou société rentable : autonomie non calculable")
    return fundamentals, notes


def load_history(db: Database, symbol: str, news_id: int | None, now: datetime) -> list[dict[str, Any]]:
    cutoff = iso(now - timedelta(days=HISTORY_DAYS))
    rows = db.query(
        "SELECT n.title, n.t_published, c.event_type FROM catalysts c JOIN news n ON n.id = c.news_id "
        "WHERE c.symbol = ? AND n.id != ? AND COALESCE(n.t_published, n.t_seen) >= ? "
        "ORDER BY COALESCE(n.t_published, n.t_seen) DESC LIMIT ?",
        (symbol, news_id or -1, cutoff, HISTORY_LIMIT),
    )
    return [{"date": (r["t_published"] or "")[:10], "type": r["event_type"], "titre": r["title"][:160]} for r in rows]


async def gather_dossier(
    db: Database, symbol: str, news_id: int | None, now: datetime, *, fetcher: Fetcher = yfinance_fetch, timeout: float = 25.0
) -> Dossier:
    """Ne lève jamais : tout échec devient une note « donnée manquante »."""
    dossier = Dossier()
    try:
        dossier.history = load_history(db, symbol, news_id, now)
    except Exception as exc:  # noqa: BLE001
        dossier.notes.append("historique de la société indisponible")
        log.warning("dossier %s : historique indisponible (%r)", symbol, exc)
    try:
        raw = await asyncio.wait_for(asyncio.to_thread(fetcher, symbol), timeout=timeout)
        dossier.fundamentals, notes = summarize_fundamentals(raw.get("info") or {})
        dossier.notes += notes
        dossier.headlines = raw.get("news") or []
        if raw.get("info_error"):
            dossier.notes.append("fondamentaux indisponibles (Yahoo Finance)")
        if not dossier.headlines:
            dossier.notes.append("aucun titre de presse récent récupéré")
    except Exception as exc:  # noqa: BLE001 — y compris TimeoutError
        dossier.notes.append("fondamentaux et titres de presse indisponibles (Yahoo Finance)")
        log.warning("dossier %s : yfinance indisponible (%r)", symbol, exc)
    return dossier
