"""Branchement du bloc démo : tâche de fond de `catalyst run`, et test de connexion."""

from __future__ import annotations

import asyncio
import logging

import httpx

from catalyst.analyst import build_analyst
from catalyst.config import AppConfig
from catalyst.demo.agent import decide
from catalyst.demo.broker import AlpacaPaperBroker, BrokerError
from catalyst.demo.store import BotReader, TradeStore
from catalyst.demo.trader import DemoTrader
from catalyst.ingest.stream import NewsStream
from catalyst.market.yf import YFinanceProvider

log = logging.getLogger(__name__)


def start_demo(cfg: AppConfig, bot_database: str) -> asyncio.Task | None:
    """None = bloc désactivé ou sans clés : le bot tourne exactement comme avant."""
    if not cfg.settings.demo.enabled or cfg.alpaca_paper_keys is None:
        return None
    return asyncio.create_task(_run(cfg, bot_database, cfg.alpaca_paper_keys))


async def _run(cfg: AppConfig, bot_database: str, keys: tuple[str, str]) -> None:
    try:
        # Son propre client IA : une décision démo en cours ne fait pas attendre l'analyse d'une alerte
        workflow = build_analyst(cfg.settings.analyst, None)
        if workflow is None:
            log.warning("trades démo inactifs : aucun fournisseur d'IA")
            return
        async with httpx.AsyncClient(timeout=20) as http:
            trader = DemoTrader(
                cfg.settings.demo, TradeStore(cfg.settings.demo.database_path), BotReader(bot_database), AlpacaPaperBroker(*keys, http),
                YFinanceProvider(cfg.settings.market), lambda facts, text: decide(workflow, facts, text),
                priced_in=cfg.thresholds.priced_in,
            )  # fmt: skip
            log.info("trades démo actifs (compte fictif Alpaca)")
            await trader.run_forever()
    except Exception:  # jamais d'effet sur le bot
        log.exception("trades démo arrêtés")


async def check_demo(cfg: AppConfig) -> int:
    if cfg.alpaca_paper_keys is None:
        print("✗ ALPACA_PAPER_KEY et ALPACA_PAPER_SECRET absents de .env")
        return 1
    async with httpx.AsyncClient(timeout=20) as http:
        broker = AlpacaPaperBroker(*cfg.alpaca_paper_keys, http)
        try:
            account, is_open = await broker.account(), await broker.is_open()
        except BrokerError as exc:
            hint = " — ces clés ne sont pas celles du compte démo (paper)" if exc.status in (401, 403) else ""
            print(f"✗ {exc}{hint}")
            return 1
    blocked = account.get("trading_blocked") or account.get("account_blocked")
    print(f"{'✗ compte bloqué' if blocked else '✓ compte démo connecté'} : {float(account['equity']):,.0f} $ fictifs, marché {'ouvert' if is_open else 'fermé'}")
    try:
        await NewsStream(cfg.alpaca_paper_keys, lambda headline: None).check()
        print("✓ flux Benzinga en direct : connecté")
    except Exception as exc:  # noqa: BLE001 — complément facultatif : le compte démo peut marcher sans lui
        print(f"✗ flux Benzinga en direct : {exc} (si `catalyst run` tourne, l'arrêter d'abord : une seule connexion est permise)")
    return int(bool(blocked))
