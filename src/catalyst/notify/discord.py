"""Alerte Discord (webhook) : message 1 = résumé chiffré, message 2 = prompt Grok facile à copier."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

import httpx

from catalyst.models import FLAG_LABELS_FR, SEVERE_FLAGS, Catalyst, MarketFeatures, NewsItem, ScoreResult, Tier
from catalyst.notify.format import (
    EVENT_LABELS,
    FIRMNESS_LABELS,
    HALT_LABELS,
    PRICED_IN_LABELS,
    fmt_duration,
    fmt_money,
    fmt_pct,
    fmt_price,
    fmt_time_et,
    fr_number,
    source_label,
)
from catalyst.notify.grok_prompt import build_grok_prompt

log = logging.getLogger(__name__)

_COLORS = {Tier.A: 0x2ECC71, Tier.B: 0xF39C12, Tier.C: 0x95A5A6}
_BADGES = {Tier.A: "🟢", Tier.B: "🟠", Tier.C: "⚪"}
CHECKLIST = (
    "☐ Communiqué lu à la source\n☐ Contrat ferme ? montant « jusqu'à » ?\n"
    "☐ Dilution / financement ?\n☐ Contre-thèse Grok lue\n☐ Stop et taille définis (paper)"
)


def _trim(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _field(name: str, lines: list[str], inline: bool = False) -> dict:
    value = "\n".join(line for line in lines if line) or "n/d"
    return {"name": _trim(name, 256), "value": _trim(value, 1024), "inline": inline}


def build_alert_messages(
    news: NewsItem,
    cat: Catalyst,
    feat: MarketFeatures,
    score: ScoreResult,
    *,
    latency_seconds: float | None,
    score_id: int | None = None,
) -> list[dict]:
    listing = cat.listing
    assert listing is not None
    comps = score.components
    cur = feat.quote_currency or ""

    catalyst_lines = [f"**{EVENT_LABELS[cat.event_type]}**"]
    if cat.monetary_value:
        value = fmt_money(cat.monetary_value, cat.currency)
        if cat.currency and cat.currency != "USD" and cat.value_usd:
            value += f" (≈ {fmt_money(cat.value_usd, 'USD')})"
        catalyst_lines.append(f"Valeur : {value}")
    if cat.duration_months:
        annual = comps.get("annual_value_usd")
        extra = f" → {fmt_money(annual, 'USD')}/an" if annual else ""
        catalyst_lines.append(f"Durée : {cat.duration_months:.0f} mois{extra}")
    catalyst_lines.append(f"Fermeté : {FIRMNESS_LABELS[cat.firmness]}")
    if cat.offer_price_per_share:
        catalyst_lines.append(f"Prix offert : {fmt_price(cat.offer_price_per_share)} {cat.offer_currency or ''}/action")
    if cat.counterparty:
        catalyst_lines.append(f"Contrepartie : {cat.counterparty}")

    materiality_lines = []
    if comps.get("revenue_ratio") is not None:
        materiality_lines.append(f"Valeur/an ÷ revenus TTM : {fmt_pct(comps['revenue_ratio'], signed=False)}")
    if comps.get("mcap_ratio") is not None:
        materiality_lines.append(f"Valeur ÷ capitalisation : {fmt_pct(comps['mcap_ratio'], signed=False)}")
    if comps.get("earnings_impact") is not None:
        materiality_lines.append(
            f"Impact bénéfice implicite ÷ cap. : {fmt_pct(comps['earnings_impact'], signed=False)} "
            f"(marge supposée {fmt_pct(comps.get('margin_assumed'), signed=False)})"
        )
    if comps.get("premium") is not None:
        materiality_lines.append(f"Prime vs cours pré-annonce : {fmt_pct(comps['premium'])}")
    if comps.get("spread_remaining") is not None:
        materiality_lines.append(f"Écart restant vs prix d'offre : {fmt_pct(comps['spread_remaining'])}")
    if feat.market_cap_usd:
        materiality_lines.append(f"Capitalisation : {fmt_money(feat.market_cap_usd, 'USD')}")
    materiality_lines.append(f"Score matérialité : {fr_number(score.materiality, 2)}")

    delay = f" (retard ~{feat.delay_minutes} min)" if feat.delay_minutes else ""
    market_lines = [
        f"Dernier : {fmt_price(feat.last_price)} {cur}{delay}",
        f"Réf. pré-annonce : {fmt_price(feat.ref_price)} ({feat.ref_method or 'n/d'})",
    ]
    if feat.move_pct is not None:
        atr = f" = {feat.move_atr:+.1f} ATR".replace(".", ",") if feat.move_atr is not None else ""
        market_lines.append(f"Δ depuis la publication : {fmt_pct(feat.move_pct)}{atr}")
    rvol = f"{feat.rvol:.1f}×".replace(".", ",") if feat.rvol is not None else "N/A"
    market_lines.append(f"RVOL : {rvol} · Halt : {HALT_LABELS[feat.halt.status]}" + (f" ({feat.halt.source})" if feat.halt.source else ""))
    market_lines.append(f"Priced-in : {PRICED_IN_LABELS[score.priced_in]}")

    risk_lines = [f"ADV 20 j : {fmt_money(feat.adv20_usd, 'USD')}"]
    if score.max_position_usd:
        risk_lines.append(f"Position max (% ADV) : {fmt_money(score.max_position_usd, 'USD')}")
    if score.risk:
        risk_lines.append(
            f"Stop suggéré : {fmt_price(score.risk.stop)} {cur} (entrée {fmt_price(score.risk.entry)}, "
            f"ATR {fmt_price(feat.atr)})"
        )
        risk_lines.append(f"Taille max : {score.risk.max_shares} actions")

    quality = [("⛔ " if f in SEVERE_FLAGS else "⚠ ") + FLAG_LABELS_FR.get(f, f) for f in score.flags]

    fields = [
        _field("Catalyseur", catalyst_lines, inline=True),
        _field("Matérialité", materiality_lines, inline=True),
        _field("Marché", market_lines),
        _field("Liquidité & risque (paper trading)", risk_lines),
    ]
    if score.reasons:
        fields.append(_field("Pourquoi pas niveau A", [f"• {r}" for r in score.reasons]))
    if quality:
        fields.append(_field("Qualité des données", quality))
    fields.append(_field("Checklist avant décision", [CHECKLIST]))

    header = (
        f"{_BADGES[score.tier]} **Niveau {score.tier.value} — {listing.yahoo_symbol} · {cat.company or listing.symbol} · "
        f"{EVENT_LABELS[cat.event_type]}**\n"
        f"Publié {fmt_time_et(news.t_published)} ({source_label(news.source)}) · alerte après {fmt_duration(latency_seconds)}"
    )
    summary = {
        "content": _trim(header, 2000),
        "embeds": [
            {
                "title": _trim(news.title, 256),
                "url": news.url or None,
                "color": _COLORS[score.tier],
                "fields": fields[:25],
                "footer": {
                    "text": "Aide à la décision — pas un conseil financier"
                    + (f" · score #{score_id}" if score_id is not None else "")
                },
            }
        ],
        "allowed_mentions": {"parse": []},
    }
    if not news.url:
        summary["embeds"][0].pop("url")

    prompt = build_grok_prompt(news, cat, feat, score)
    prompt_messages = []
    chunk_size = 1900
    for i in range(0, len(prompt), chunk_size):
        part = prompt[i : i + chunk_size]
        label = "**Prompt Grok** (copier-coller) :\n" if i == 0 else ""
        prompt_messages.append({"content": f"{label}```text\n{part}\n```", "allowed_mentions": {"parse": []}})
    return [summary, *prompt_messages]


def build_halt_message(symbol: str, source: str, at_text: str) -> list[dict]:
    return [{"content": f"⏸ **Halt {source} : {symbol}** ({at_text}) — nouvelle probablement en attente.", "allowed_mentions": {"parse": []}}]


class Notifier(Protocol):
    channel: str

    async def send(self, messages: list[dict]) -> tuple[bool, str | None]: ...


class DiscordNotifier:
    channel = "discord"

    def __init__(self, webhook_url: str, client: httpx.AsyncClient):
        self.webhook_url = webhook_url
        self.client = client

    async def send(self, messages: list[dict]) -> tuple[bool, str | None]:
        for payload in messages:
            for _attempt in range(3):
                try:
                    resp = await self.client.post(self.webhook_url, json=payload, params={"wait": "true"})
                except httpx.HTTPError as exc:
                    return False, repr(exc)
                if resp.status_code == 429:
                    try:
                        retry_after = float(resp.json().get("retry_after", 1.0))
                    except ValueError:
                        retry_after = 1.0
                    await asyncio.sleep(min(retry_after, 10.0))
                    continue
                if resp.is_success:
                    break
                return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
            else:
                return False, "rate limited"
        return True, None


def messages_to_text(messages: list[dict]) -> str:
    out: list[str] = []
    for msg in messages:
        if msg.get("content"):
            out.append(msg["content"])
        for embed in msg.get("embeds", []):
            out.append(f"## {embed.get('title', '')}  {embed.get('url', '')}")
            for field in embed.get("fields", []):
                out.append(f"[{field['name']}]\n{field['value']}")
            if footer := embed.get("footer", {}).get("text"):
                out.append(f"— {footer}")
    return "\n".join(out)


class ConsoleNotifier:
    channel = "console"

    def __init__(self, stream=None):  # noqa: ANN001
        import sys

        self.stream = stream or sys.stdout

    async def send(self, messages: list[dict]) -> tuple[bool, str | None]:
        print("=" * 80, file=self.stream)
        print(messages_to_text(messages), file=self.stream)
        print("=" * 80, file=self.stream, flush=True)
        return True, None
