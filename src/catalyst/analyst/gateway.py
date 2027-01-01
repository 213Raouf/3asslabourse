"""Passerelle de débit + nouvelles tentatives pour les appels LLM : une limite par minute ne doit JAMAIS faire planter le bot.

Principes (suivent la doc Gemini « Retry strategy » : backoff exponentiel, jitter, retry seulement sur les erreurs
transitoires, nombre d'essais plafonné) :

1. PROACTIF : on espace nos appels pour rester sous `requests_per_minute` (fenêtre glissante de 60 s). Si le serveur
   répond quand même 429, la limite effective est réduite (AIMD : division par 2, puis remontée progressive).
2. RÉACTIF : sur 429 / 503 / 5xx / timeout / erreur réseau, on attend puis on réessaie, au plus `max_attempts` fois.
   Le délai suivi est celui que le serveur indique (`retryDelay`, `Retry-After`) ; à défaut, backoff exponentiel avec jitter.
   L'attente est PARTAGÉE : si un appel apprend qu'il faut attendre 30 s, les appels en file d'attente attendent aussi.
3. QUOTA DU JOUR : attendre ne sert à rien. Le fournisseur est désactivé jusqu'à minuit (heure du Pacifique), et le workflow
   bascule sur le fournisseur de secours s'il y en a un.
4. FATAL (clé invalide, requête incorrecte, contenu bloqué) : aucune nouvelle tentative.
5. BORNES : attente maximale par essai, durée totale maximale par appel : jamais de boucle infinie, jamais de blocage de plusieurs minutes.

Aucune dépendance à un SDK : les backends convertissent leurs erreurs en `LLMCallError` ; la passerelle ne connaît que ça.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TypeVar
from zoneinfo import ZoneInfo

from catalyst.config import RetryConfig
from catalyst.timeutil import UTC

log = logging.getLogger(__name__)
T = TypeVar("T")

PACIFIC = ZoneInfo("America/Los_Angeles")
WINDOW_SECONDS = 60.0
WINDOW_MARGIN = 1.0  # marge au-delà de la fenêtre de 60 s (les fenêtres du serveur ne sont pas alignées sur les nôtres)
SERVER_DELAY_PAD = 1.0  # on ajoute 1 s au délai demandé par le serveur
DAILY_RESET_PAD = timedelta(minutes=2)
URGENT_SLOTS = 2  # places réservées à la voie rapide, en plus de `max_concurrency`


class ErrorKind(StrEnum):
    RATE_LIMIT = "RATE_LIMIT"  # limite par minute : attendre puis réessayer
    DAILY_QUOTA = "DAILY_QUOTA"  # quota du jour épuisé : inutile d'attendre
    OVERLOADED = "OVERLOADED"  # 503 / 529 / 5xx
    TIMEOUT = "TIMEOUT"
    NETWORK = "NETWORK"
    EMPTY = "EMPTY"  # réponse vide (parfois transitoire)
    AUTH = "AUTH"  # clé invalide / refusée : fatal
    BAD_REQUEST = "BAD_REQUEST"  # 400 / 404 / 422 : fatal (le backend peut tenter de s'adapter)
    BLOCKED = "BLOCKED"  # contenu bloqué par les filtres de sécurité : fatal
    OTHER = "OTHER"


RETRYABLE = frozenset({ErrorKind.RATE_LIMIT, ErrorKind.OVERLOADED, ErrorKind.TIMEOUT, ErrorKind.NETWORK, ErrorKind.EMPTY})


class LLMCallError(Exception):
    """Erreur normalisée d'un appel LLM (levée par les backends)."""

    def __init__(self, kind: ErrorKind, message: str = "", *, status: int | None = None, retry_after: float | None = None):
        super().__init__(f"{kind.value}{f' ({status})' if status else ''}: {message}")
        self.kind = kind
        self.message = message
        self.status = status
        self.retry_after = retry_after  # secondes demandées par le serveur, si indiquées


class GatewayError(Exception):
    """L'appel a échoué définitivement (après nouvelles tentatives, ou erreur non réessayable)."""

    def __init__(self, provider: str, kind: ErrorKind, message: str, *, permanent: bool = False):
        super().__init__(f"[{provider}] {kind.value}: {message}")
        self.provider = provider
        self.kind = kind
        self.message = message
        self.permanent = permanent  # True : ce fournisseur est désactivé (quota du jour, clé refusée)


def next_pacific_midnight(now: datetime) -> datetime:
    """Prochaine remise à zéro des quotas journaliers de Gemini (minuit, heure du Pacifique) + petite marge."""
    local = now.astimezone(PACIFIC)
    nxt = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return nxt.astimezone(UTC) + DAILY_RESET_PAD


class Gateway:
    """Une passerelle par fournisseur : concurrence limitée, cadence limitée, nouvelles tentatives encadrées."""

    def __init__(
        self,
        name: str,
        *,
        requests_per_minute: float,
        max_concurrency: int,
        retry: RetryConfig,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.name = name
        self.rpm_max = max(0.0, requests_per_minute)
        self.rpm = self.rpm_max  # cadence effective (réduite après un 429, remontée après des succès)
        self.retry = retry
        self._clock, self._sleep, self._rng, self._wall = clock, sleep, rng, wall_clock
        self._sem = asyncio.Semaphore(max(1, max_concurrency))
        self._urgent = asyncio.Semaphore(URGENT_SLOTS)
        self._pace_lock = asyncio.Lock()
        self._stamps: deque[float] = deque()
        self._blocked_until = 0.0
        self.disabled_until: datetime | None = None
        self.disabled_reason: str | None = None
        self.disabled_kind: ErrorKind = ErrorKind.OTHER
        self.stats = {"calls": 0, "retries": 0, "rate_limited": 0, "waited_seconds": 0.0}

    # ------------------------------------------------------------------ disponibilité
    @property
    def available(self) -> bool:
        if self.disabled_until is None:
            return True
        if self.disabled_until != datetime.max.replace(tzinfo=UTC) and self._wall() >= self.disabled_until:
            self.disabled_until = self.disabled_reason = None
            log.info("[%s] fournisseur réactivé (quota remis à zéro)", self.name)
            return True
        return False

    def _disable(self, until: datetime | None, reason: str, kind: ErrorKind) -> None:
        self.disabled_until = until or datetime.max.replace(tzinfo=UTC)
        self.disabled_reason = reason
        self.disabled_kind = kind
        when = "jusqu'au redémarrage" if until is None else f"jusqu'à {until.astimezone(PACIFIC):%d/%m %H:%M} (heure du Pacifique)"
        log.warning("[%s] fournisseur désactivé %s : %s", self.name, when, reason)

    # ------------------------------------------------------------------ cadence
    def _slots(self) -> int:
        return max(1, int(self.rpm)) if self.rpm_max > 0 else 0

    def _prune(self, now: float) -> None:
        while self._stamps and now - self._stamps[0] >= WINDOW_SECONDS + WINDOW_MARGIN:
            self._stamps.popleft()

    async def _wait_turn(self, deadline: float) -> None:
        """Attend (sans jamais dépasser `deadline`) que la cadence ET l'éventuelle pause demandée par le serveur le permettent."""
        async with self._pace_lock:
            while True:
                now = self._clock()
                wait = max(0.0, self._blocked_until - now)
                slots = self._slots()
                if slots:
                    self._prune(now)
                    if len(self._stamps) >= slots:
                        wait = max(wait, self._stamps[0] + WINDOW_SECONDS + WINDOW_MARGIN - now)
                if wait <= 0:
                    break
                if now + wait > deadline:
                    raise GatewayError(self.name, ErrorKind.RATE_LIMIT, "délai maximal dépassé en attendant la fenêtre de débit")
                self.stats["waited_seconds"] += wait
                log.info("[%s] limite de débit : attente de %.0f s avant le prochain appel", self.name, wait)
                await self._sleep(wait)
            self._stamps.append(self._clock())

    def _penalize(self) -> None:
        if self.rpm_max > 0:
            self.rpm = max(1.0, self.rpm / 2)

    def _reward(self) -> None:
        if self.rpm_max > 0 and self.rpm < self.rpm_max:
            self.rpm = min(self.rpm_max, self.rpm + 0.5)

    # ------------------------------------------------------------------ nouvelles tentatives
    def _delay_for(self, attempt: int, exc: LLMCallError) -> float:
        if exc.retry_after is not None and exc.retry_after >= 0:
            return exc.retry_after + SERVER_DELAY_PAD + self._rng() * 2.0  # délai du serveur + marge + jitter
        base = self.retry.base_delay_seconds * (2 ** (attempt - 1))
        return min(base, self.retry.max_wait_seconds) * (0.75 + 0.5 * self._rng())  # backoff exponentiel, jitter ±25 %

    async def call(self, fn: Callable[[], Awaitable[T]], *, label: str = "", urgent: bool = False) -> T:
        if not self.available:
            raise GatewayError(self.name, self.disabled_kind, f"fournisseur désactivé ({self.disabled_reason})", permanent=True)
        started = self._clock()
        deadline = started + self.retry.total_deadline_seconds
        async with self._urgent if urgent else self._sem:
            attempt = 0
            while True:
                attempt += 1
                await self._wait_turn(deadline)
                self.stats["calls"] += 1
                try:
                    result = await fn()
                except LLMCallError as exc:
                    self._handle_error(exc, attempt, started, deadline, label)
                    continue
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — un backend qui n'a pas normalisé son erreur : on n'insiste pas
                    raise GatewayError(self.name, ErrorKind.OTHER, f"{type(exc).__name__}: {exc}") from exc
                self._reward()
                return result

    def _recheck_at(self, exc: LLMCallError) -> datetime | None:
        return self._wall() + timedelta(seconds=exc.retry_after) if exc.retry_after else None

    def _handle_error(self, exc: LLMCallError, attempt: int, started: float, deadline: float, label: str) -> None:
        """Décide : lever (fatal / épuisé) ou retourner (l'appelant boucle et réessaie après l'attente enregistrée)."""
        tag = f"{self.name}{':' + label if label else ''}"
        if exc.kind == ErrorKind.DAILY_QUOTA:
            until = self._recheck_at(exc) or next_pacific_midnight(self._wall())
            self._disable(until, "quota épuisé", ErrorKind.DAILY_QUOTA)
            raise GatewayError(self.name, exc.kind, exc.message, permanent=True) from exc
        if exc.kind == ErrorKind.AUTH:
            self._disable(self._recheck_at(exc), "connexion ou clé API refusée", ErrorKind.AUTH)
            raise GatewayError(self.name, exc.kind, exc.message, permanent=True) from exc
        if exc.kind not in RETRYABLE:
            raise GatewayError(self.name, exc.kind, exc.message) from exc

        if exc.kind == ErrorKind.RATE_LIMIT:
            self.stats["rate_limited"] += 1
            self._penalize()
        if attempt >= self.retry.max_attempts:
            raise GatewayError(self.name, exc.kind, f"échec après {attempt} essais ({exc.message})") from exc
        delay = self._delay_for(attempt, exc)
        if delay > self.retry.max_wait_seconds:
            raise GatewayError(
                self.name, exc.kind, f"le serveur demande d'attendre {delay:.0f} s (maximum accepté : {self.retry.max_wait_seconds:.0f} s)"
            ) from exc
        if self._clock() + delay > deadline:
            raise GatewayError(self.name, exc.kind, "durée totale maximale atteinte") from exc
        # pause partagée : les autres appels en file d'attente patientent aussi
        self._blocked_until = max(self._blocked_until, self._clock() + delay)
        self.stats["retries"] += 1
        log.warning(
            "[%s] %s — nouvelle tentative %d/%d dans %.0f s (cadence effective : %s req/min)",
            tag, exc.kind.value, attempt + 1, self.retry.max_attempts, delay, f"{self.rpm:.1f}" if self.rpm_max else "illimitée",
        )
