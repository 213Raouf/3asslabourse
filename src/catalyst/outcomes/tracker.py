"""Mesure de ce qui s'est réellement passé après chaque signal (alerté OU non).

Pour chaque score : prix à +15 min, +60 min, clôture du jour, +1 et +5 séances, avec MFE/MAE
(meilleur gain / pire perte atteints entre-temps). Base de la mesure des faux positifs et des manqués.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta

from catalyst.market.base import MarketDataProvider
from catalyst.models import Bar, MarketData
from catalyst.store.db import Database
from catalyst.timeutil import (
    et_date,
    is_weekday,
    iso,
    next_weekday,
    parse_iso,
    session_close_dt,
    session_open_dt,
    session_state,
    utcnow,
)

log = logging.getLogger(__name__)

SETTLE = timedelta(minutes=20)  # marge après la clôture avant de lire la barre journalière
INTRADAY_RETENTION = timedelta(days=6)  # les barres 1 min ne sont disponibles que quelques jours
GIVE_UP_AFTER = timedelta(days=4)


def _session_date(entry: datetime):  # noqa: ANN202
    """Séance de référence : celle du signal, ou la suivante si le signal est arrivé après la clôture."""
    d = et_date(entry)
    if not is_weekday(d) or entry >= session_close_dt(d):
        d = next_weekday(d)
    return d


OPEN_HORIZON = "open15m"  # signal hors séance : prix 15 min après l'ouverture de la séance suivante


def outcome_targets(entry: datetime, horizons: list[str]) -> list[tuple[str, datetime]]:
    targets: list[tuple[str, datetime]] = []
    state, _ = session_state(entry)
    if state != "OPEN":
        # Hors séance, « +15 min » mesure un titre fermé (0 %) : la vraie réaction se lit à l'ouverture suivante.
        targets.append((OPEN_HORIZON, session_open_dt(_session_date(entry)) + timedelta(minutes=15)))
    for h in horizons:
        if h.endswith("m") and h[:-1].isdigit():
            targets.append((h, entry + timedelta(minutes=int(h[:-1]))))
        elif h == "eod":
            targets.append((h, session_close_dt(_session_date(entry)) + SETTLE))
        elif h.endswith("d") and h[:-1].isdigit():
            d = _session_date(entry)
            for _ in range(int(h[:-1])):
                d = next_weekday(d)
            targets.append((h, session_close_dt(d) + SETTLE))
    return targets


def _returns(price: float, entry: float | None, ref: float | None) -> tuple[float | None, float | None]:
    ret_entry = price / entry - 1 if entry else None
    ret_ref = price / ref - 1 if ref else None
    return ret_entry, ret_ref


def evaluate_outcome(row: sqlite3.Row | dict, md: MarketData, now: datetime) -> dict | None:
    """Renvoie les champs à mettre à jour, ou None si la donnée n'est pas encore disponible."""
    entry_time = parse_iso(row["entry_time"])
    due = parse_iso(row["due_at"])
    entry, ref = row["entry_price"], row["ref_price"]
    horizon = row["horizon"]
    assert entry_time is not None and due is not None

    if horizon.endswith("m"):
        if now - entry_time > INTRADAY_RETENTION:
            return {"status": "UNAVAILABLE", "note": "barres 1 min expirées"}
        intraday = md.intraday_bars()
        bars: list[Bar] = [b for b in intraday if entry_time <= b.t < due]
        if bars:
            price = bars[-1].c
        else:
            # aucune transaction dans la fenêtre : prix inchangé = dernière transaction connue avant l'échéance
            before = [b for b in intraday if b.t < due]
            later = [b for b in intraday if b.t >= due]
            if before and (later or now - due > timedelta(hours=1)):
                price = before[-1].c
            elif now - due > GIVE_UP_AFTER:
                return {"status": "UNAVAILABLE", "note": "aucune donnée intrajournalière"}
            else:
                return None
    else:
        target_date = et_date(due - SETTLE)
        daily = md.daily_bars()
        candidates = [b for b in daily if et_date(b.t) >= target_date]
        if not candidates:
            if now - due > GIVE_UP_AFTER:
                return {"status": "UNAVAILABLE", "note": "barre journalière absente"}
            return None
        target = candidates[0]  # jour férié : première séance disponible
        price = target.c
        bars = [b for b in daily if et_date(entry_time) <= et_date(b.t) <= et_date(target.t)]

    ret_entry, ret_ref = _returns(price, entry, ref)
    mfe = max(b.h for b in bars) / entry - 1 if entry and bars else None
    mae = min(b.l for b in bars) / entry - 1 if entry and bars else None
    return {
        "status": "DONE",
        "measured_at": iso(now),
        "price": price,
        "ret_entry": ret_entry,
        "ret_ref": ret_ref,
        "mfe": mfe,
        "mae": mae,
    }


class OutcomeTracker:
    def __init__(self, db: Database, provider: MarketDataProvider):
        self.db = db
        self.provider = provider

    async def run_once(self, now: datetime | None = None) -> int:
        now = now or utcnow()
        pending = self.db.pending_outcomes(now)
        by_symbol: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for row in pending:
            by_symbol[row["symbol"]].append(row)
        done = 0
        for symbol, rows in by_symbol.items():
            try:
                md = await asyncio.to_thread(self.provider.fetch, symbol)
            except Exception as exc:  # fournisseur indisponible : on réessaiera au prochain passage
                log.warning("suivi %s impossible : %r", symbol, exc)
                continue
            for row in rows:
                update = evaluate_outcome(row, md, now)
                if update:
                    self.db.update_outcome(int(row["id"]), **update)
                    done += 1
        return done
