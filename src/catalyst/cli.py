"""Point d'entrée en ligne de commande : `catalyst <commande>`."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

import httpx

from catalyst.config import AppConfig, load_config
from catalyst.store.db import Database
from catalyst.timeutil import parse_iso, utcnow

log = logging.getLogger("catalyst")


def _http(cfg: AppConfig) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=cfg.sources.request_timeout_seconds,
        headers={"User-Agent": cfg.sources.user_agent},
        # Connexions gardées ouvertes entre deux lectures (5 s par défaut) : 0,05 s par flux au lieu de 0,3 à 0,5 s
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=50, keepalive_expiry=120),
    )


def _provider(cfg: AppConfig, market_json: str | None = None):  # noqa: ANN202
    if market_json:
        from catalyst.market.static import StaticProvider

        return StaticProvider.from_file(market_json)
    from catalyst.market.yf import YFinanceProvider

    return YFinanceProvider(cfg.settings.market)


def _notifier(cfg: AppConfig, http: httpx.AsyncClient, dry_run: bool):  # noqa: ANN202
    from catalyst.notify.discord import ConsoleNotifier, DiscordNotifier

    if dry_run or cfg.settings.notifier.kind == "console":
        return ConsoleNotifier()
    if not cfg.discord_webhook_url:
        log.warning("DISCORD_WEBHOOK_URL absent : alertes affichées dans la console")
        return ConsoleNotifier()
    return DiscordNotifier(cfg.discord_webhook_url, http)


def _llm(cfg: AppConfig, disabled: bool):  # noqa: ANN202
    if disabled:
        return None
    from catalyst.extract.llm import build_llm_extractor

    ex = cfg.settings.extractor
    return build_llm_extractor(
        ex.kind,
        anthropic_model=ex.anthropic_model,
        anthropic_effort=ex.anthropic_effort,
        ollama_model=ex.ollama_model,
        ollama_base_url=cfg.ollama_base_url,
    )


def _build_pipeline(cfg: AppConfig, db: Database, http: httpx.AsyncClient, args: argparse.Namespace):  # noqa: ANN202
    from catalyst.market.fx import FxRates
    from catalyst.pipeline import Pipeline

    offline = bool(getattr(args, "market_json", None))
    return Pipeline(
        cfg,
        db,
        provider=_provider(cfg, getattr(args, "market_json", None)),
        fx=FxRates(cfg.settings.fx, live=not offline),
        notifier=_notifier(cfg, http, getattr(args, "dry_run", False)),
        http=http,
        llm=_llm(cfg, getattr(args, "no_llm", False)),
        analyst=_analyst(cfg, db, getattr(args, "no_ai", False)),
        fetch_bodies=not offline,
    )


def _analyst(cfg: AppConfig, db: Database, disabled: bool):  # noqa: ANN202
    if disabled:
        return None
    from catalyst.analyst import build_analyst

    return build_analyst(cfg.settings.analyst, db)


def _since(value: str | None) -> datetime | None:
    return parse_iso(value) if value else None


# ----------------------------------------------------------------------------- commandes
async def cmd_run(cfg: AppConfig, args: argparse.Namespace) -> int:
    db = Database(args.db or cfg.settings.database_path)
    async with _http(cfg) as http:
        pipeline = _build_pipeline(cfg, db, http, args)
        if args.once:
            stats = await pipeline.poll_once()
            await pipeline.drain()
            print(json.dumps(stats, ensure_ascii=False))
            return 0
        log.info("démarrage : %d flux, poll toutes les %ds", len(cfg.sources.feeds), cfg.sources.poll_interval_seconds)
        from catalyst.keepawake import allow_sleep, prevent_sleep

        if cfg.settings.system.keep_awake and prevent_sleep():
            log.info("anti-veille actif : Windows ne mettra pas le PC en veille automatique tant que le bot tourne")
        demo = None
        if not args.dry_run and not args.no_ai:
            from catalyst.demo.run import start_demo

            demo = start_demo(cfg, db.path)
        try:
            await pipeline.run_forever()
        finally:
            if demo is not None:
                demo.cancel()
            allow_sleep()
    return 0


async def cmd_check_apis(cfg: AppConfig, args: argparse.Namespace) -> int:
    """Code 1 seulement si une source a DISPARU ; un blocage ou une panne passagère reste un avertissement."""
    from catalyst.apicheck import check_apis

    async with _http(cfg) as http:
        results = await check_apis(cfg, http)
    for r in results:
        print(f"{ {'OK': '✓', 'GONE': '✗', 'UNSURE': '⚠'}[r.state] } {r.name:28s} {r.note}")
    return int(any(r.state == "GONE" for r in results))


async def cmd_events(cfg: AppConfig, args: argparse.Namespace) -> int:
    """Met à jour le radar d'événements, envoie ce qui est dû, puis affiche l'agenda."""
    from catalyst.timeutil import et_date

    db = Database(args.db or cfg.settings.database_path)
    async with _http(cfg) as http:
        args.no_llm = True
        pipeline = _build_pipeline(cfg, db, http, args)
        sent = await pipeline.events.tick(force=True)
    everything = db.upcoming_events(et_date(utcnow()))
    rows = everything if args.all else [r for r in everything if r["level"] == "MAJOR"]
    print(f"{sent} message(s) envoyé(s) · {len(everything)} événement(s) à venir, dont {sum(r['level'] == 'MAJOR' for r in everything)} majeur(s)")
    for r in rows:
        print(f"  {'≤' if r['by'] else ' '} {r['day']}  {r['symbol']:8s} {r['kind']:11s} {r['title'][:90]}")
    return 0


async def cmd_check_feeds(cfg: AppConfig, args: argparse.Namespace) -> int:
    from catalyst.ingest.rss import FeedPoller
    from catalyst.market.halts import parse_nasdaq_halts

    status = 0
    async with _http(cfg) as http:
        poller = FeedPoller(http, cfg.sources.request_timeout_seconds)
        for feed in cfg.sources.feeds:
            if not feed.enabled or not feed.url:
                print(f"- {feed.name:24s} désactivé")
                continue
            items = await poller.poll(feed)
            err = poller.last_error.get(feed.name)
            if err:
                status = 1
                print(f"✗ {feed.name:24s} ERREUR {err}")
            else:
                with_time = sum(1 for i in items if i.t_published)
                print(f"✓ {feed.name:24s} {len(items):3d} éléments ({with_time} avec heure de publication)")
                for item in items[:3]:
                    print(f"      · {item.title[:100]}")
        if cfg.sources.halts.enabled and cfg.sources.halts.nasdaq_rss:
            try:
                resp = await http.get(cfg.sources.halts.nasdaq_rss, follow_redirects=True)
                resp.raise_for_status()
                print(f"✓ {'nasdaq_halts':24s} {len(parse_nasdaq_halts(resp.content))} halts en cours")
            except httpx.HTTPError as exc:
                status = 1
                print(f"✗ {'nasdaq_halts':24s} ERREUR {exc!r}")
        await poller.aclose()
    return status


def _read_release(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return json.loads(text)
    lines = [line for line in text.splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    return {"title": lines[0].strip() if lines else path.stem, "body": "\n".join(lines[1:]).strip()}


async def cmd_inject(cfg: AppConfig, args: argparse.Namespace) -> int:
    """Analyse un communiqué local (test de bout en bout sans attendre le flux)."""
    cfg.settings.quality.enabled = False  # on veut voir l'alerte, même si le tri de qualité la garderait pour le soir
    from catalyst.models import NewsItem
    from catalyst.textutil import title_hash

    data = _read_release(Path(args.file))
    now = utcnow()
    published = parse_iso(args.published or data.get("published")) or now
    news = NewsItem(
        source=args.source or data.get("source", "manual"),
        url=data.get("url"),
        external_id=f"inject:{args.file}:{now.isoformat()}",
        title=args.title or data["title"],
        body=data.get("body", ""),
        t_published=published,
        t_seen=now,
    )
    db = Database(args.db or cfg.settings.database_path)
    async with _http(cfg) as http:
        pipeline = _build_pipeline(cfg, db, http, args)
        news.db_id = db.insert_news(news, title_hash(news.title), "NEW", keyword_hits=pipeline.keywords.match(news.title).hits())
        result = await pipeline.analyze(news)
        await pipeline.drain()
    print(f"\nRésultat : {result.status}" + (f" — niveau {result.score.tier.value}" if result.score else ""))
    if result.catalyst and result.catalyst.rejected:
        print(f"Rejeté : {result.catalyst.reject_reason}")
    if result.score and not result.alerted:
        print("Raisons : " + ("; ".join(result.score.reasons) or "—"))
    return 0


async def cmd_demo(cfg: AppConfig, args: argparse.Namespace) -> int:
    """Trades démo : vérifie la connexion au compte fictif, ou affiche les résultats."""
    from catalyst.demo.report import demo_report
    from catalyst.demo.run import check_demo

    if args.action == "check":
        return await check_demo(cfg)
    text = demo_report(cfg.settings.demo.database_path, args.db or cfg.settings.database_path)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"rapport écrit : {args.out}")
    else:
        print(text)
    return 0


async def cmd_ai_check(cfg: AppConfig, args: argparse.Namespace) -> int:
    """Un appel minimal par fournisseur et par modèle : vérifie clé, nom du modèle et format de sortie, quota quasi nul."""
    from catalyst.analyst import build_analyst

    db = Database(args.db or cfg.settings.database_path)
    workflow = build_analyst(cfg.settings.analyst, db)
    if workflow is None:
        print("✗ aucun fournisseur IA utilisable : installer Claude Code et s'y connecter, ou renseigner GEMINI_API_KEY dans .env")
        return 1
    status = 0
    for provider, model, ok, note in await workflow.self_test():
        print(f"{'✓' if ok else '✗'} {provider:10s} {model:28s} {note}")
        status |= 0 if ok else 1
    for backend, gateway in workflow.providers:
        search = "oui" if backend.supports_search else "non"
        print(f"  {backend.name}: recherche web {search} · cadence {gateway.rpm_max:g} req/min · {gateway.stats['retries']} nouvelle(s) tentative(s) pendant le test")
    return status


async def cmd_track(cfg: AppConfig, args: argparse.Namespace) -> int:
    from catalyst.outcomes.tracker import OutcomeTracker

    db = Database(args.db or cfg.settings.database_path)
    done = await OutcomeTracker(db, _provider(cfg, args.market_json)).run_once()
    print(f"résultats mesurés : {done}")
    return 0


def cmd_report(cfg: AppConfig, args: argparse.Namespace) -> int:
    from catalyst.outcomes.report import build_report

    db = Database(args.db or cfg.settings.database_path)
    text = build_report(db, _since(args.since))
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"rapport écrit : {args.out}")
    else:
        print(text)
    return 0


def cmd_speed(cfg: AppConfig, args: argparse.Namespace) -> int:
    from catalyst.outcomes.speed import speed_report

    print(speed_report(Database(args.db or cfg.settings.database_path), cfg.settings.demo.database_path, _since(args.since)))
    return 0


def cmd_audit(cfg: AppConfig, args: argparse.Namespace) -> int:
    """Ce que les cours ont fait après les nouvelles écartées (filtrées, rejetées, notées C)."""
    from datetime import timedelta

    from catalyst.outcomes.audit import audit_report, run_audit

    db = Database(args.db or cfg.settings.database_path)
    since = _since(args.since) or (utcnow() - timedelta(days=7))
    cad = cfg.settings.fx.static_to_usd.get("CAD", 0.72)
    items = run_audit(db, since, cfg.settings.listing.exchange_priority, cad, utcnow())
    text = audit_report(items, since)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"audit écrit : {args.out}")
    else:
        print(text)
    return 0


def cmd_replay(cfg: AppConfig, args: argparse.Namespace) -> int:
    from catalyst.backtest.replay import replay, replay_report

    db = Database(args.db or cfg.settings.database_path)
    rows = replay(db, cfg, _since(args.since), reextract=args.reextract)
    print(replay_report(rows, horizon=args.horizon))
    return 0


async def cmd_eval_extract(cfg: AppConfig, args: argparse.Namespace) -> int:
    from catalyst.extract.evaluate import evaluate, format_eval, load_golden

    cases = load_golden(args.dir)
    if not cases:
        print(f"aucun fichier JSON dans {args.dir}")
        return 1
    llm = _llm(cfg, disabled=not args.llm)
    result = await evaluate(cases, cfg.settings.listing.exchange_priority, llm)
    print(f"{len(cases)} communiqués · extracteur : {'rules+' + llm.name if llm else 'rules'}\n")
    print(format_eval(result))
    return 0


# ----------------------------------------------------------------------------- parseur
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="catalyst", description="Catalyst Radar — détection de catalyseurs (HITL)")
    parser.add_argument("--config", default="config", help="dossier de configuration (défaut : config)")
    parser.add_argument("--db", default=None, help="chemin de la base SQLite (défaut : settings.yaml)")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--log-file", default=None, help="écrit le journal dans ce fichier (UTF-8, ajout) au lieu de la console")
    sub =parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="surveille les flux en continu")
    p.add_argument("--once", action="store_true", help="un seul cycle puis sortie")
    p.add_argument("--dry-run", action="store_true", help="alertes dans la console au lieu de Discord")
    p.add_argument("--no-llm", action="store_true", help="force l'extraction par règles seules")
    p.add_argument("--no-ai", action="store_true", help="désactive l'analyste IA (aucun appel à Gemini / Claude)")

    p = sub.add_parser("events", help="événements à venir : met à jour, envoie les alertes dues, affiche l'agenda")
    p.add_argument("--dry-run", action="store_true", help="messages dans la console au lieu de Discord")
    p.add_argument("--market-json", help="données de marché statiques (mode hors-ligne)")
    p.add_argument("--no-ai", action="store_true", help="contrats sans montant jugés d'après l'historique seulement")
    p.add_argument("--all", action="store_true", help="affiche aussi les événements jugés mineurs")

    sub.add_parser("check-apis", help="vérifie que chaque source existe encore (échec = disparue, avertissement = bloquée ou en panne)")

    sub.add_parser("check-feeds", help="vérifie que chaque flux RSS répond")

    p = sub.add_parser("inject", help="analyse un communiqué local (.txt : 1re ligne = titre, ou .json)")
    p.add_argument("file")
    p.add_argument("--title")
    p.add_argument("--published", help="heure de publication ISO 8601 (défaut : maintenant)")
    p.add_argument("--source")
    p.add_argument("--market-json", help="données de marché statiques (mode hors-ligne)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-llm", action="store_true")
    p.add_argument("--no-ai", action="store_true")

    sub.add_parser("ai-check", help="teste les fournisseurs IA (clé, modèles, format de sortie) avec un appel minimal")

    p = sub.add_parser("demo", help="trades démo (argent fictif) : « check » teste le compte, « report » montre les résultats")
    p.add_argument("action", choices=["check", "report"])
    p.add_argument("--out", help="écrit le rapport dans un fichier Markdown")

    p = sub.add_parser("track", help="mesure les résultats arrivés à échéance")
    p.add_argument("--market-json")

    p = sub.add_parser("report", help="rapport de performance")
    p.add_argument("--since", help="date ISO (ex. 2026-11-01)")
    p.add_argument("--out", help="écrit le rapport dans un fichier Markdown")

    p = sub.add_parser("speed", help="temps de chaque étape, de la parution à l'ordre, et résultats selon la vitesse")
    p.add_argument("--since", help="date ISO (ex. 2027-01-04)")

    p = sub.add_parser("audit", help="mesure ce qu'ont fait les cours après les nouvelles écartées (filtrées, rejetées, C)")
    p.add_argument("--since", help="date ISO (défaut : 7 derniers jours)")
    p.add_argument("--out", help="écrit l'audit dans un fichier Markdown")

    p = sub.add_parser("replay", help="rejoue l'historique avec les seuils actuels")
    p.add_argument("--since")
    p.add_argument("--horizon", default="1d")
    p.add_argument("--reextract", action="store_true", help="ré-extrait aussi les catalyseurs (règles seules)")

    p = sub.add_parser("eval-extract", help="précision de l'extraction sur le golden set")
    p.add_argument("--dir", default="tests/fixtures/golden")
    p.add_argument("--llm", action="store_true", help="inclut l'extracteur LLM configuré")
    return parser


def _force_utf8() -> None:
    """Console Windows (cp1252) : évite les UnicodeEncodeError sur les emojis et ✓ / ✗."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    args = build_parser().parse_args(argv)
    # --log-file : utile sans console (pythonw lancé par le Planificateur de tâches, où stdout/stderr valent None).
    log_kwargs: dict = {"filename": args.log_file, "encoding": "utf-8"} if args.log_file else {}
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s : %(message)s",
        **log_kwargs,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # yfinance logue « possibly delisted » en ERROR pour des barres 1 min vides (normal sur les juniors illiquides) ;
    # les vrais échecs restent tracés par YFinanceProvider (md.errors + drapeaux de qualité de données).
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    cfg = load_config(args.config)
    handlers = {
        "run": cmd_run,
        "events": cmd_events,
        "check-apis": cmd_check_apis,
        "check-feeds": cmd_check_feeds,
        "inject": cmd_inject,
        "ai-check": cmd_ai_check,
        "demo": cmd_demo,
        "track": cmd_track,
        "report": cmd_report,
        "speed": cmd_speed,
        "audit": cmd_audit,
        "replay": cmd_replay,
        "eval-extract": cmd_eval_extract,
    }
    handler = handlers[args.command]
    try:
        if inspect.iscoroutinefunction(handler):
            return asyncio.run(handler(cfg, args))
        return handler(cfg, args)
    except KeyboardInterrupt:
        return 130
    except Exception:
        logging.getLogger("catalyst").exception("arrêt sur erreur inattendue")
        raise


if __name__ == "__main__":
    sys.exit(main())
