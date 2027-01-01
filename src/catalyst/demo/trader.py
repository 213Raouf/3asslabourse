"""Cycle de vie d'un trade démo.

    ATTENTE -> (agent) -> PASSE
                       -> ENVOI -> OUVERT -> SORTIE -> FERME
Fins sans trade : PASSE (choix de l'agent), ECARTE (règle du bot), REFUSE (courtier), NON_EXECUTE, PERDU (position introuvable).
Chaque état est écrit AVANT l'appel au courtier : après un arrêt brutal, l'ordre est retrouvé par son identifiant, jamais renvoyé en double.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any

from catalyst.analyst.agents import build_facts
from catalyst.config import DemoConfig, PricedInConfig
from catalyst.demo.agent import Decision
from catalyst.demo.broker import AlpacaPaperBroker, BrokerError
from catalyst.demo.store import BotReader, TradeStore
from catalyst.extract.deterministic import strip_boilerplate
from catalyst.market.base import MarketDataProvider
from catalyst.models import Catalyst, MarketData, MarketFeatures, NewsItem, ScoreResult
from catalyst.quant.atr import wilder_atr
from catalyst.quant.features import pre_news_daily, reference_price
from catalyst.timeutil import et_date, is_trading_day, iso, parse_iso, session_close_dt, session_open_dt, session_state, utcnow

log = logging.getLogger(__name__)

Decide = Callable[[dict[str, Any], str], Awaitable[Decision | None]]

DONE = {"filled", "canceled", "expired", "rejected", "replaced"}
LOOKBACK = timedelta(days=5)  # week-end prolongé compris
MAX_ATTEMPTS = 3  # appels à l'IA restés sans réponse
US_EXCHANGES = {"NASDAQ", "NYSE", "NYSE_AMERICAN"}
SESSIONS_HELD = {"SEANCE": 0, "1_JOUR": 1, "5_JOURS": 5}


# =========================================================================== règles (sans réseau)
def us_symbol(cat: Catalyst) -> str | None:
    """Cotation américaine de la société, même si le bot suit sa cotation canadienne."""
    listings = ([cat.listing] if cat.listing else []) + cat.other_listings
    return next((li.symbol.upper() for li in listings if li.exchange in US_EXCHANGES), None)


def add_sessions(day: date, count: int) -> date:
    while count > 0:
        day += timedelta(days=1)
        count -= is_trading_day(day, "US")
    return day


def entry_window(t_alert: datetime, cfg: DemoConfig) -> tuple[datetime, datetime]:
    """Tout de suite si la séance est ouverte, sinon peu après l'ouverture suivante (les ordres avec stop exigent la séance)."""
    length = timedelta(minutes=cfg.entry_window_minutes)
    wait = timedelta(minutes=cfg.after_open_minutes)
    day = et_date(t_alert)
    if is_trading_day(day, "US"):
        start = max(t_alert, session_open_dt(day) + wait)
        if start + length <= session_close_dt(day, "US"):
            return start, start + length
    start = session_open_dt(add_sessions(day, 1)) + wait
    return start, start + length


def exit_time(entry: datetime, duration: str, cfg: DemoConfig) -> datetime:
    day = add_sessions(et_date(entry), SESSIONS_HELD[duration])
    return session_close_dt(day, "US") - timedelta(minutes=cfg.before_close_minutes)


def plan(action: str, price: float, atr: float, cfg: DemoConfig) -> dict[str, float] | None:
    """Même risque en dollars pour chaque trade. None si une seule action dépasse déjà la limite."""
    sign = 1 if action == "ACHETER" else -1
    distance = min(max(cfg.stop_atr * atr, 0.02 * price), 0.3 * price)
    limit = price * (1 + sign * cfg.max_slippage_pct / 100)
    qty = int(min(cfg.risk_usd / distance, cfg.max_position_usd / price))
    if qty < 1:
        return None
    return {"qty": qty, "limit_price": limit, "stop": limit - sign * distance, "target": limit + sign * cfg.reward_ratio * distance}


def moved_too_far(
    action: str, latest: float, seen: float, before_news: float | None, atr: float, *, max_drift_pct: float, max_atr: float
) -> str | None:
    """Le mouvement espéré est-il déjà fait ? Seul un mouvement dans le sens du trade compte."""
    sign = 1 if action == "ACHETER" else -1
    if sign * (latest / seen - 1) * 100 > max_drift_pct:
        return "prix parti pendant la décision"
    if before_news and sign * (latest - before_news) / atr >= max_atr:
        return "prix déjà trop loin depuis la nouvelle"
    return None


def fills(orders: list[dict]) -> tuple[float, float]:
    """(quantité exécutée, prix moyen)"""
    done = [(float(o.get("filled_qty") or 0), float(o.get("filled_avg_price") or 0)) for o in orders]
    qty = sum(q for q, _ in done)
    return qty, sum(q * p for q, p in done) / qty if qty else 0.0


# =========================================================================== exécution
class DemoTrader:
    def __init__(
        self, cfg: DemoConfig, store: TradeStore, bot: BotReader, broker: AlpacaPaperBroker, provider: MarketDataProvider, decide: Decide,
        *, priced_in: PricedInConfig | None = None, clock: Callable[[], datetime] = utcnow,
    ):  # fmt: skip
        self.priced_in = priced_in or PricedInConfig()
        self._last_alert = 0
        self.cfg, self.store, self.bot, self.broker, self.provider, self.decide, self.clock = cfg, store, bot, broker, provider, decide, clock

    async def run_forever(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # le bloc démo ne doit jamais gêner le bot
                log.exception("trades démo : cycle en échec")
            for _ in range(self.cfg.interval_seconds):  # une nouvelle alerte n'attend pas la fin de l'intervalle
                await asyncio.sleep(1)
                if self.bot.newest() > self._last_alert:
                    break

    async def tick(self) -> None:
        self.collect()
        # Entrées d'abord, pendant que la nouvelle est fraîche. Listes lues avant : un ordre tout juste envoyé est suivi au passage suivant.
        steps = ((self._try_entry, ("ATTENTE",)), (self._follow_entry, ("ENVOI",)), (self._follow_position, ("OUVERT", "SORTIE")))
        for step, rows in [(step, self.store.with_status(*statuses)) for step, statuses in steps]:
            for row in rows:
                try:
                    await step(row)
                except BrokerError as exc:  # panne passagère : on réessaie au prochain passage
                    log.warning("trade démo %s : %s", row["symbol"], exc)
                except Exception:
                    log.exception("trade démo %s en échec", row["symbol"])

    # ----------------------------------------------------------------- nouvelles alertes
    def collect(self) -> None:
        newest = self.bot.newest()
        for alert in self.bot.alerts_since(self.clock() - LOOKBACK, self._last_alert):
            cat = Catalyst.model_validate_json(alert["catalyst"])
            symbol = us_symbol(cat)
            start, end = entry_window(parse_iso(alert["t_alert"]), self.cfg)
            self.store.add(
                alert_key=f"{alert['id']}:{alert['t_alert']}", score_id=alert["score_id"], title=alert["title"], tier=alert["tier"],
                symbol=symbol or (cat.listing.yahoo_symbol if cat.listing else "?"), event_type=alert["event_type"], t_alert=alert["t_alert"],
                status="ATTENTE" if symbol else "ECARTE", note=None if symbol else "aucune cotation américaine (Alpaca ne couvre pas le Canada)",
                enter_from=iso(start), enter_until=iso(end),
                race_from=alert["t_seen"] if start <= parse_iso(alert["t_alert"]) else None,  # entrée immédiate : la course est lancée
            )  # fmt: skip
        self._last_alert = newest

    # ----------------------------------------------------------------- entrée
    def _drop(self, row: sqlite3.Row, note: str, status: str = "ECARTE") -> None:
        self.store.update(row["id"], status=status, note=note[:300])
        log.info("trade démo %s : %s (%s)", row["symbol"], status, note)

    async def _try_entry(self, row: sqlite3.Row) -> None:
        now = self.clock()
        if now < parse_iso(row["enter_from"]):
            return
        if now > parse_iso(row["enter_until"]):
            return self._drop(row, row["note"] or "trop tard (bot arrêté ?)")
        if session_state(now, "US")[0] != "OPEN":
            return
        busy = self.store.with_status("ENVOI", "OUVERT", "SORTIE")
        if any(t["symbol"] == row["symbol"] for t in busy):
            return self._drop(row, "trade déjà en cours sur ce titre")
        if len(busy) >= self.cfg.max_open:
            return self._drop(row, f"déjà {self.cfg.max_open} trades ouverts")
        day = iso(session_open_dt(et_date(now)))
        if self.store.query("SELECT COUNT(*) n FROM trades WHERE decided_at >= ?", (day,))[0]["n"] >= self.cfg.max_decisions_per_day:
            return self._drop(row, "limite de décisions du jour atteinte")
        yahoo = row["symbol"].replace(".", "-")
        is_open, asset, md = await asyncio.gather(  # trois questions indépendantes, posées en même temps
            self.broker.is_open(), self.broker.asset(row["symbol"]), asyncio.to_thread(self.provider.fetch, yahoo)
        )
        if not is_open:
            return
        if not asset or not asset.get("tradable"):
            return self._drop(row, "titre non offert par le courtier démo")
        atr = wilder_atr([b for b in md.daily_bars() if et_date(b.t) < et_date(now)])
        if not md.last_price or not atr or md.quote_currency not in (None, "USD"):
            self.store.update(row["id"], note="cours ou volatilité indisponible")
            return
        if md.quote_time is None or now - md.quote_time > timedelta(minutes=self.cfg.max_quote_age_minutes):
            # Titre suspendu ou sans échange : on attend la reprise, un jour au plus
            if now - parse_iso(row["enter_from"]) < timedelta(days=1):
                self.store.update(row["id"], note="titre suspendu ou sans échange", enter_until=iso(now + timedelta(days=1)), race_from=None)
            else:
                self._drop(row, "titre suspendu ou sans échange")
            return

        if self._too_slow(row):
            return self._drop(row, "décision trop lente")

        alert = self.bot.alerts_since(parse_iso(row["t_alert"]), int(row["alert_key"].split(":")[0]) - 1)[0]
        cat = Catalyst.model_validate_json(alert["catalyst"])
        ready = self.bot.decision(row["score_id"]) if cat.listing and cat.listing.symbol.upper() == row["symbol"] else None
        if ready is not None and row["race_from"] and ready["price"]:  # voie rapide : déjà décidé, sur ce titre et il y a un instant
            decision, seen_price, latest, decided_at = Decision.model_validate_json(ready["data"]), ready["price"], md.last_price, ready["at"]
        else:
            decision = await self._ask(row, md, alert, cat)
            if decision is None:
                return
            seen_price, decided_at = md.last_price, iso(self.clock())
            latest = await asyncio.to_thread(self.provider.quote, yahoo) or md.last_price  # le cours a bougé pendant la réflexion
        decided = {"decided_at": decided_at, "action": decision.action, "quality": decision.qualite, "duration": decision.duree, "reason": decision.raison}
        self.store.update(row["id"], **decided)
        if decision.action == "PASSER":
            return self._drop(row, "l'agent a passé", "PASSE")
        if decision.action == "VENDRE" and not (asset.get("shortable") and asset.get("easy_to_borrow")):
            return self._drop(row, "vente à découvert impossible sur ce titre")
        if self._too_slow(row):
            return self._drop(row, "décision trop lente")
        news_at = parse_iso(alert["t_published"]) or parse_iso(alert["t_seen"])
        before, _, _ = reference_price(md.intraday_bars(), pre_news_daily(md.daily_bars(), news_at), news_at)
        why = moved_too_far(
            decision.action, latest, seen_price, before, atr, max_drift_pct=self.cfg.max_slippage_pct,
            max_atr=self.priced_in.priced_in_atr_for(cat.event_type),
        )  # fmt: skip
        if why:
            return self._drop(row, why)
        # Jamais plus cher que le prix vu par l'IA + 1 % (l'inverse à la vente)
        sized = plan(decision.action, (min if decision.action == "ACHETER" else max)(latest, seen_price), atr, self.cfg)
        if sized is None:
            return self._drop(row, "une seule action dépasse la taille maximale")
        client_id = f"catalyst-{uuid.uuid4().hex}"
        self.store.update(row["id"], status="ENVOI", note=None, client_id=client_id, submitted_at=iso(self.clock()), **sized)
        try:
            await self.broker.enter(
                symbol=row["symbol"], side="buy" if decision.action == "ACHETER" else "sell", qty=int(sized["qty"]), limit=sized["limit_price"],
                stop=sized["stop"], target=sized["target"], client_id=client_id,
            )  # fmt: skip
        except BrokerError as exc:
            if not exc.refused:
                raise  # peut-être reçu quand même : vérifié au prochain passage
            self._drop(row, str(exc), "REFUSE")

    def _too_slow(self, row: sqlite3.Row) -> bool:
        """Nouvelle lue en séance seulement : hors séance ou pendant une suspension, rien ne presse."""
        return bool(row["race_from"]) and self.clock() - parse_iso(row["race_from"]) > timedelta(seconds=self.cfg.max_decision_seconds)

    async def _ask(self, row: sqlite3.Row, md: MarketData, alert: sqlite3.Row, cat: Catalyst) -> Decision | None:
        feat = MarketFeatures.model_validate_json(alert["snapshot"])
        news = NewsItem(
            source=alert["source"], title=alert["title"], summary=alert["summary"] or "", body=alert["body"] or "", url=alert["url"],
            t_published=parse_iso(alert["t_published"]), t_seen=parse_iso(alert["t_seen"]),
        )  # fmt: skip
        facts = {
            "maintenant": {
                "heure_utc": iso(self.clock()), "ticker": row["symbol"], "prix_usd": md.last_price, "cloture_precedente": md.prev_close,
                "variation_du_jour_pct": round((md.last_price / md.prev_close - 1) * 100, 2) if md.prev_close else None,
            },
            "au_moment_de_l_alerte": build_facts(news, cat, feat, ScoreResult.model_validate_json(alert["score"])),
        }  # fmt: skip
        decision = await self.decide(facts, strip_boilerplate(news.text))
        if decision is None:
            attempts = row["attempts"] + 1
            self.store.update(row["id"], attempts=attempts, note="l'IA n'a pas répondu")
            if attempts >= MAX_ATTEMPTS:
                self._drop(row, "l'IA n'a pas répondu")
        return decision

    async def _follow_entry(self, row: sqlite3.Row) -> None:
        now = self.clock()
        order = await self.broker.order(row["client_id"])
        if order is None:
            return self._drop(row, "ordre jamais reçu par le courtier", "NON_EXECUTE")
        if order["status"] not in DONE:
            if now - parse_iso(row["submitted_at"]) > timedelta(minutes=self.cfg.fill_timeout_minutes):
                await self.broker.cancel(order["id"])
            return
        qty, price = fills([order])
        if not qty:
            return self._drop(row, f"prix parti trop vite ({order['status']})", "NON_EXECUTE")
        entry_at = parse_iso(order.get("filled_at")) or now
        fields: dict[str, Any] = {"status": "OUVERT", "qty": qty, "entry_price": price, "entry_at": iso(entry_at)}
        if order["status"] == "filled":
            fields["exit_due"] = iso(exit_time(entry_at, row["duration"], self.cfg))
        else:  # annulé après une exécution partielle : ses ordres de sortie ne sont pas garantis, on referme
            fields |= {"exit_due": iso(now), "exit_reason": "PARTIEL"}
        self.store.update(row["id"], **fields)

    # ----------------------------------------------------------------- position ouverte
    async def _follow_position(self, row: sqlite3.Row) -> None:
        now = self.clock()
        order = await self.broker.order(row["client_id"])
        if order is None:
            return self._drop(row, "ordre introuvable (compte démo réinitialisé ?)", "PERDU")
        legs = order.get("legs") or []
        closing = await self.broker.order(row["close_id"]) if row["close_id"] else None
        exits = [*legs, *([closing] if closing else [])]
        out_qty, out_price = fills(exits)
        if out_qty >= row["qty"]:
            return self._finish(row, exits, out_price, legs)

        live = [leg for leg in legs if leg["status"] not in DONE]
        if row["status"] == "OUVERT":
            if live and now < parse_iso(row["exit_due"]):
                return
            # durée écoulée, ou plus aucun stop actif : on sort
            self.store.update(row["id"], status="SORTIE", exit_reason=row["exit_reason"] or ("DUREE" if live else "SANS_STOP"))
        if live:  # d'abord libérer les actions réservées par le stop et l'objectif
            return await self.broker.cancel(live[0]["id"])
        if closing is not None and closing["status"] not in DONE:
            return
        if not await self.broker.is_open():
            return
        sign = 1 if row["action"] == "ACHETER" else -1
        held = await self.broker.position_qty(row["symbol"]) * sign
        if held <= 0:  # fermée à la main : vendre quand même ouvrirait une position inverse
            return self._drop(row, "position fermée hors du bot", "PERDU")
        if closing is not None and fills([closing])[0]:  # notre ordre de sortie annulé à la main en cours de route
            return self._drop(row, "sortie interrompue hors du bot", "PERDU")
        close_id = f"catalyst-{uuid.uuid4().hex}"
        self.store.update(row["id"], close_id=close_id)
        await self.broker.close(symbol=row["symbol"], side="sell" if sign > 0 else "buy", qty=min(held, row["qty"] - out_qty), client_id=close_id)

    def _finish(self, row: sqlite3.Row, exits: list[dict], price: float, legs: list[dict]) -> None:
        sign = 1 if row["action"] == "ACHETER" else -1
        last = max((o for o in exits if float(o.get("filled_qty") or 0)), key=lambda o: o.get("filled_at") or "")
        reason = row["exit_reason"]
        if last in legs:
            reason = "OBJECTIF" if last.get("type") == "limit" else "STOP"
        self.store.update(
            row["id"], status="FERME", exit_price=price, exit_at=last.get("filled_at") or iso(self.clock()), exit_reason=reason,
            pnl_usd=sign * (price - row["entry_price"]) * row["qty"], pnl_pct=sign * (price / row["entry_price"] - 1),
        )  # fmt: skip
        log.info("trade démo %s fermé (%s) : %+.1f %%", row["symbol"], reason, sign * (price / row["entry_price"] - 1) * 100)
