"""Backends LLM interchangeables (Gemini, Claude) derrière une interface minimale.

Chaque backend :
- traduit ses erreurs SDK en `LLMCallError` (la passerelle décide ensuite d'attendre, réessayer ou abandonner) ;
- désactive le retry intégré de son SDK (la passerelle est le SEUL endroit qui réessaie : pas de cumul, et on respecte le
  délai demandé par le serveur, que le retry du SDK ignore) ;
- ne mélange jamais recherche web et sortie structurée dans le même appel (le workflow les sépare en deux agents).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from catalyst.analyst.gateway import ErrorKind, LLMCallError
from catalyst.config import AnalystConfig

log = logging.getLogger(__name__)

ROLES = ("triage", "research", "analyst")


@dataclass(frozen=True)
class Source:
    title: str
    url: str


@dataclass
class LLMResult:
    text: str
    model: str
    sources: list[Source] = field(default_factory=list)
    searched: bool = False


class LLMBackend(Protocol):
    name: str
    supports_search: bool

    def model_for(self, role: str) -> str: ...

    async def generate(
        self, role: str, *, system: str, user: str, schema: dict | None = None, search: bool = False, max_tokens: int = 8000
    ) -> LLMResult: ...

    def adapt_to_error(self, error_message: str) -> bool:
        """Désactive une option que l'API vient de refuser (400). Renvoie True si quelque chose a changé (on peut réessayer)."""
        ...


# --------------------------------------------------------------------------- utilitaires
def parse_retry_delay(value: Any) -> float | None:
    """« 34s », « 34.5s », « 500ms », 12 -> secondes."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.fullmatch(r"\s*([0-9]*\.?[0-9]+)\s*(ms|s)?\s*", str(value))
    if not m:
        return None
    seconds = float(m.group(1))
    return seconds / 1000 if m.group(2) == "ms" else seconds


def strip_additional_properties(schema: Any) -> Any:
    """Gemini n'a pas besoin de `additionalProperties` (la validation Pydantic côté bot reste stricte)."""
    if isinstance(schema, dict):
        return {k: strip_additional_properties(v) for k, v in schema.items() if k != "additionalProperties"}
    if isinstance(schema, list):
        return [strip_additional_properties(v) for v in schema]
    return schema


def extract_json(text: str) -> Any:
    """Tolère les blocs ```json et le texte autour de l'objet."""
    cleaned = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text.strip())
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start == -1 or end <= start:
            raise
        return json.loads(cleaned[start : end + 1])


def _transport_error(exc: BaseException) -> LLMCallError | None:
    """Erreurs réseau / délai dépassé, quel que soit le client HTTP sous-jacent (httpx, httpx2, aiohttp...)."""
    name = type(exc).__name__
    module = type(exc).__module__ or ""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "Timeout" in name:
        return LLMCallError(ErrorKind.TIMEOUT, f"{name}: {exc}")
    if isinstance(exc, (ConnectionError, OSError)) or module.split(".")[0] in {"httpx", "httpx2", "aiohttp", "httpcore", "ssl"}:
        return LLMCallError(ErrorKind.NETWORK, f"{name}: {exc}")
    return None


def schema_instructions(schema: dict) -> str:
    return "\n\nRéponds UNIQUEMENT par un objet JSON valide conforme à ce schéma (aucun texte autour) :\n" + json.dumps(
        strip_additional_properties(schema), ensure_ascii=False
    )


# --------------------------------------------------------------------------- Gemini
def normalize_gemini_error(exc: Any) -> LLMCallError:
    """errors.APIError du SDK google-genai -> LLMCallError.

    Format réel observé : exc.details = {"error": {"code", "message", "status", "details": [{"@type": ..., ...}]}}.
    Sur un 429 le serveur joint `google.rpc.RetryInfo.retryDelay` (« 34s ») et `google.rpc.QuotaFailure.violations[].quotaId`
    (« …PerMinute… » vs « …PerDay… » : seul le second signifie « inutile d'attendre »).
    """
    code = getattr(exc, "code", None)
    status = (getattr(exc, "status", None) or "").upper()
    message = (getattr(exc, "message", None) or str(exc))[:300]
    details = getattr(exc, "details", None)
    body = details.get("error", details) if isinstance(details, dict) else {}
    items = body.get("details", []) if isinstance(body, dict) else []
    retry_after = None
    quota_ids: list[str] = []
    reasons: list[str] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("@type", ""))
        if kind.endswith("RetryInfo"):
            retry_after = parse_retry_delay(item.get("retryDelay"))
        elif kind.endswith("QuotaFailure"):
            quota_ids += [str(v.get("quotaId", "")) + " " + str(v.get("quotaMetric", "")) for v in item.get("violations", []) if isinstance(v, dict)]
        elif kind.endswith("ErrorInfo"):
            reasons.append(str(item.get("reason", "")))
    if retry_after is None:  # en-tête HTTP Retry-After, si le SDK expose la réponse
        headers = getattr(getattr(exc, "response", None), "headers", None)
        try:
            retry_after = parse_retry_delay(headers.get("retry-after")) if headers else None
        except Exception:  # noqa: BLE001
            retry_after = None

    if code == 429 or status == "RESOURCE_EXHAUSTED":
        haystack = " ".join(quota_ids + [message]).lower()
        if "perday" in haystack.replace(" ", "").replace("_", "") or "per day" in haystack or "daily" in haystack:
            return LLMCallError(ErrorKind.DAILY_QUOTA, message, status=429)
        return LLMCallError(ErrorKind.RATE_LIMIT, message, status=429, retry_after=retry_after)
    if "API_KEY_INVALID" in reasons or code in (401, 403) or status in {"UNAUTHENTICATED", "PERMISSION_DENIED"}:
        return LLMCallError(ErrorKind.AUTH, message, status=code)
    if code == 400 and status == "FAILED_PRECONDITION":
        return LLMCallError(ErrorKind.AUTH, message, status=code)  # facturation / pays non supporté : fatal
    if code in (400, 404, 413, 422) or status in {"INVALID_ARGUMENT", "NOT_FOUND"}:
        return LLMCallError(ErrorKind.BAD_REQUEST, message, status=code)
    if code == 408 or code == 504 or status == "DEADLINE_EXCEEDED":
        return LLMCallError(ErrorKind.TIMEOUT, message, status=code, retry_after=retry_after)
    if code is not None and code >= 500:
        return LLMCallError(ErrorKind.OVERLOADED, message, status=code, retry_after=retry_after)
    return LLMCallError(ErrorKind.OTHER, message, status=code)


class GeminiBackend:
    name = "gemini"

    def __init__(self, cfg: AnalystConfig, api_key: str, client: Any = None):
        self.cfg = cfg.gemini
        self.max_tokens_cap = cfg.max_tokens
        self.supports_search = bool(self.cfg.google_search)
        self._thinking_off: set[str] = set()
        self._prompt_schema = False  # True : le schéma est décrit dans le prompt (l'API a refusé response_json_schema)
        if client is None:
            from google import genai
            from google.genai import types

            client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(
                    timeout=int(self.cfg.timeout_seconds * 1000),  # le SDK attend des millisecondes
                    retry_options=types.HttpRetryOptions(attempts=1),  # pas de retry du SDK : la passerelle s'en charge
                ),
            )
        self._client = client

    def model_for(self, role: str) -> str:
        return self.cfg.models.get(role) or self.cfg.models["analyst"]

    def adapt_to_error(self, error_message: str) -> bool:
        msg = error_message.lower()
        if "thinking" in msg and not self._thinking_off >= set(self.cfg.models.values()):
            self._thinking_off |= set(self.cfg.models.values())
            log.warning("[gemini] niveau de réflexion refusé par l'API : désactivé (%s)", error_message[:120])
            return True
        if any(k in msg for k in ("schema", "response_mime", "mime type", "additionalproperties")) and not self._prompt_schema:
            self._prompt_schema = True
            log.warning("[gemini] schéma JSON refusé par l'API : bascule sur un schéma décrit dans le prompt (%s)", error_message[:120])
            return True
        return False

    async def generate(
        self, role: str, *, system: str, user: str, schema: dict | None = None, search: bool = False, max_tokens: int = 8000
    ) -> LLMResult:
        from google.genai import errors, types

        model = self.model_for(role)
        cfg: dict[str, Any] = {"system_instruction": system, "max_output_tokens": min(max_tokens, self.max_tokens_cap)}
        level = self.cfg.thinking.get(role)
        if level and model not in self._thinking_off:
            cfg["thinking_config"] = types.ThinkingConfig(thinking_level=level.upper())
        contents = user
        if schema is not None:
            if self._prompt_schema:
                contents = user + schema_instructions(schema)
            else:
                cfg["response_mime_type"] = "application/json"
                cfg["response_json_schema"] = strip_additional_properties(schema)
        searched = bool(search and self.supports_search)
        if searched:
            cfg["tools"] = [types.Tool(google_search=types.GoogleSearch())]
        try:
            resp = await self._client.aio.models.generate_content(
                model=model, contents=contents, config=types.GenerateContentConfig(**cfg)
            )
        except errors.APIError as exc:
            raise normalize_gemini_error(exc) from exc
        except Exception as exc:  # noqa: BLE001
            normalized = _transport_error(exc)
            if normalized is None:
                raise
            raise normalized from exc
        return self._read(resp, model, searched)

    @staticmethod
    def _read(resp: Any, model: str, searched: bool) -> LLMResult:
        feedback = getattr(resp, "prompt_feedback", None)
        if feedback is not None and getattr(feedback, "block_reason", None):
            raise LLMCallError(ErrorKind.BLOCKED, f"prompt bloqué : {feedback.block_reason}")
        candidates = getattr(resp, "candidates", None) or []
        finish = str(getattr(candidates[0], "finish_reason", "") or "").upper() if candidates else ""
        text = getattr(resp, "text", None)
        if not text or not text.strip():
            if any(k in finish for k in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED", "SPII")):
                raise LLMCallError(ErrorKind.BLOCKED, f"réponse bloquée ({finish})")
            raise LLMCallError(ErrorKind.EMPTY, f"réponse vide (finish_reason={finish or 'n/d'})")
        if "MAX_TOKENS" in finish:
            raise LLMCallError(ErrorKind.OTHER, "sortie tronquée (max_output_tokens atteint)")
        sources: list[Source] = []
        grounding = getattr(candidates[0], "grounding_metadata", None) if candidates else None
        for chunk in getattr(grounding, "grounding_chunks", None) or []:
            web = getattr(chunk, "web", None)
            if web is not None and getattr(web, "uri", None):
                sources.append(Source(title=getattr(web, "title", None) or getattr(web, "domain", None) or web.uri, url=web.uri))
        return LLMResult(text=text, model=model, sources=sources, searched=searched)


# --------------------------------------------------------------------------- Claude
def normalize_anthropic_error(exc: Any) -> LLMCallError | None:
    import anthropic

    if isinstance(exc, anthropic.APITimeoutError):
        return LLMCallError(ErrorKind.TIMEOUT, str(exc))
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMCallError(ErrorKind.NETWORK, str(exc))
    if isinstance(exc, anthropic.APIStatusError):
        code = exc.status_code
        headers = getattr(getattr(exc, "response", None), "headers", None)
        retry_after = None
        try:
            retry_after = parse_retry_delay(headers.get("retry-after")) if headers else None
        except Exception:  # noqa: BLE001
            retry_after = None
        message = str(getattr(exc, "message", exc))[:300]
        if code == 429:
            return LLMCallError(ErrorKind.RATE_LIMIT, message, status=code, retry_after=retry_after)
        if code in (401, 403):
            return LLMCallError(ErrorKind.AUTH, message, status=code)
        if code in (400, 404, 413, 422):
            return LLMCallError(ErrorKind.BAD_REQUEST, message, status=code)
        if code == 408:
            return LLMCallError(ErrorKind.TIMEOUT, message, status=code, retry_after=retry_after)
        if code >= 500:  # 529 = « overloaded »
            return LLMCallError(ErrorKind.OVERLOADED, message, status=code, retry_after=retry_after)
        return LLMCallError(ErrorKind.OTHER, message, status=code)
    return None


class AnthropicBackend:
    name = "anthropic"
    MAX_CONTINUATIONS = 4

    def __init__(self, cfg: AnalystConfig, client: Any = None):
        self.cfg = cfg.anthropic
        self.max_tokens_cap = cfg.max_tokens
        self.supports_search = bool(self.cfg.web_search)
        if client is None:
            import anthropic

            client = anthropic.AsyncAnthropic(timeout=self.cfg.timeout_seconds, max_retries=0)  # retries : passerelle
        self._client = client

    def model_for(self, role: str) -> str:
        return self.cfg.models.get(role) or self.cfg.models["analyst"]

    def adapt_to_error(self, error_message: str) -> bool:
        return False

    async def generate(
        self, role: str, *, system: str, user: str, schema: dict | None = None, search: bool = False, max_tokens: int = 8000
    ) -> LLMResult:
        model = self.model_for(role)
        output_config: dict[str, Any] = {"effort": self.cfg.effort.get(role, "medium")}
        if schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": min(max_tokens, self.max_tokens_cap),
            "system": system,
            "output_config": output_config,
        }
        searched = bool(search and self.supports_search)
        if searched:
            kwargs["tools"] = [{"type": "web_search_20260209", "name": "web_search", "max_uses": self.cfg.web_search_max_uses}]
        if not model.startswith("claude-haiku"):  # repli serveur en cas de refus des classificateurs (pas disponible sur Haiku)
            kwargs["betas"] = ["server-side-fallback-2026-07-01"]
            kwargs["fallbacks"] = "default"
        messages: list[dict] = [{"role": "user", "content": user}]
        response = None
        earlier_blocks: list[Any] = []  # blocs des tours en pause : c'est là que se trouvent les résultats de recherche
        try:
            for _ in range(self.MAX_CONTINUATIONS + 1):
                response = await self._client.beta.messages.create(messages=messages, **kwargs)
                if response.stop_reason != "pause_turn":  # recherche longue : le serveur reprend là où il s'était arrêté
                    break
                earlier_blocks += list(response.content)
                messages.append({"role": "assistant", "content": response.content})
        except Exception as exc:  # noqa: BLE001
            normalized = normalize_anthropic_error(exc) or _transport_error(exc)
            if normalized is None:
                raise
            raise normalized from exc
        return self._read(response, model, searched, earlier_blocks)

    @staticmethod
    def _read(response: Any, model: str, searched: bool, earlier_blocks: list[Any] | None = None) -> LLMResult:
        if response is None:
            raise LLMCallError(ErrorKind.EMPTY, "aucune réponse")
        if response.stop_reason == "refusal":
            raise LLMCallError(ErrorKind.BLOCKED, "refus du modèle")
        if response.stop_reason == "max_tokens":
            raise LLMCallError(ErrorKind.OTHER, "sortie tronquée (max_tokens atteint)")
        text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text").strip()
        if not text:
            raise LLMCallError(ErrorKind.EMPTY, "réponse vide")
        sources: dict[str, Source] = {}
        for block in [*(earlier_blocks or []), *response.content]:
            if getattr(block, "type", None) == "web_search_tool_result" and isinstance(getattr(block, "content", None), list):
                for item in block.content:
                    url = getattr(item, "url", None)
                    if url:
                        sources[url] = Source(title=getattr(item, "title", None) or url, url=url)
            for citation in getattr(block, "citations", None) or []:
                url = getattr(citation, "url", None)
                if url and url not in sources:
                    sources[url] = Source(title=getattr(citation, "title", None) or url, url=url)
        return LLMResult(text=text, model=getattr(response, "model", None) or model, sources=list(sources.values()), searched=searched)


# --------------------------------------------------------------------------- création depuis la configuration
def anthropic_credentials_present() -> bool:
    """Clé API, jeton, ou profil `ant auth login` : sinon chaque appel échouerait en 401."""
    if any(os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_FEDERATION_RULE_ID")):
        return True
    return (Path.home() / ".config" / "anthropic").is_dir()


def gemini_api_key() -> str | None:
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or None


def build_backend(name: str, cfg: AnalystConfig) -> LLMBackend | None:
    """Renvoie le backend prêt à l'emploi, ou None (désactivé, clé absente, SDK absent) en le disant clairement dans le journal."""
    try:
        if name == "claude_code":
            if not cfg.claude_code.enabled:
                return None
            from catalyst.analyst.claude_code import ClaudeCodeBackend, find_claude

            executable = find_claude(cfg.claude_code.command)
            if executable is None:
                log.info("analyste IA : Claude Code inactif (commande `%s` introuvable)", cfg.claude_code.command)
                return None
            return ClaudeCodeBackend(cfg, executable)
        if name == "gemini":
            if not cfg.gemini.enabled:
                return None
            key = gemini_api_key()
            if not key:
                log.warning("analyste IA : Gemini inactif (renseigner GEMINI_API_KEY dans .env)")
                return None
            return GeminiBackend(cfg, key)
        if name == "anthropic":
            if not cfg.anthropic.enabled:
                return None
            if not anthropic_credentials_present():
                log.info("analyste IA : Claude inactif (pas de clé ANTHROPIC_API_KEY)")
                return None
            return AnthropicBackend(cfg)
    except ImportError as exc:
        log.warning("analyste IA : SDK %s absent (%s) — pip install -e \".[llm]\"", name, exc)
        return None
    except Exception as exc:  # noqa: BLE001 — configuration invalide : le bot doit tourner sans analyse IA
        log.warning("analyste IA : %s désactivé (%r)", name, exc)
        return None
    log.warning("analyste IA : fournisseur inconnu %r (attendu : claude_code, gemini, anthropic)", name)
    return None
