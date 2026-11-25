"""Passerelle de débit : cadence, attente sur 429, délai du serveur, quota du jour, bornes. Horloge simulée : aucun sleep réel."""

import asyncio
from datetime import datetime

import pytest

from catalyst.analyst.backends import normalize_gemini_error, parse_retry_delay
from catalyst.analyst.gateway import ErrorKind, Gateway, GatewayError, LLMCallError, next_pacific_midnight
from catalyst.config import RetryConfig
from catalyst.timeutil import UTC


class FakeTime:
    """Horloge + sleep simulés : sleep avance le temps instantanément et enregistre l'attente demandée."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def gateway(t: FakeTime, *, rpm=0.0, concurrency=1, retry: RetryConfig | None = None, wall=None) -> Gateway:
    return Gateway(
        "test", requests_per_minute=rpm, max_concurrency=concurrency, retry=retry or RetryConfig(),
        clock=t.clock, sleep=t.sleep, rng=lambda: 0.0, wall_clock=wall or (lambda: datetime(2026, 11, 24, 18, 0, tzinfo=UTC)),
    )  # fmt: skip


def flaky(*errors: LLMCallError | None, value="ok"):
    """Coroutine qui lève successivement les erreurs données (None = succès), puis réussit."""
    queue = list(errors)
    calls = {"n": 0}

    async def fn():
        calls["n"] += 1
        err = queue.pop(0) if queue else None
        if err is not None:
            raise err
        return value

    return fn, calls


async def test_rate_limit_waits_for_server_delay_then_succeeds():
    t = FakeTime()
    fn, calls = flaky(LLMCallError(ErrorKind.RATE_LIMIT, "quota", status=429, retry_after=34.0))
    assert await gateway(t).call(fn) == "ok"
    assert calls["n"] == 2
    assert t.sleeps == [pytest.approx(35.0)]  # 34 s demandées par le serveur + 1 s de marge (jitter nul ici)


async def test_backoff_is_exponential_without_server_hint_and_capped_attempts():
    t = FakeTime()
    errors = [LLMCallError(ErrorKind.OVERLOADED, "503", status=503)] * 10
    fn, calls = flaky(*errors)
    with pytest.raises(GatewayError) as exc:
        await gateway(t, retry=RetryConfig(max_attempts=4, base_delay_seconds=2.0)).call(fn)
    assert calls["n"] == 4 and exc.value.kind == ErrorKind.OVERLOADED and not exc.value.permanent  # jamais plus de 4 essais
    assert t.sleeps == [pytest.approx(1.5), pytest.approx(3.0), pytest.approx(6.0)]  # 2, 4, 8 s x 0,75 (jitter minimal simulé)


async def test_daily_quota_does_not_wait_and_disables_provider_until_pacific_midnight():
    t = FakeTime()
    wall = {"now": datetime(2026, 11, 24, 18, 0, tzinfo=UTC)}  # 10 h du matin à Los Angeles
    gw = gateway(t, wall=lambda: wall["now"])
    fn, calls = flaky(LLMCallError(ErrorKind.DAILY_QUOTA, "RPD", status=429))
    with pytest.raises(GatewayError) as exc:
        await gw.call(fn)
    assert exc.value.permanent and calls["n"] == 1 and t.sleeps == []  # aucune attente inutile
    assert not gw.available
    with pytest.raises(GatewayError):  # désactivé : aucun appel réseau tenté
        await gw.call(fn)
    assert calls["n"] == 1
    wall["now"] = datetime(2026, 11, 25, 8, 5, tzinfo=UTC)  # minuit PST = 08:00 UTC
    assert gw.available


@pytest.mark.parametrize("kind", [ErrorKind.BAD_REQUEST, ErrorKind.BLOCKED, ErrorKind.OTHER])
async def test_fatal_errors_are_not_retried(kind):
    t = FakeTime()
    fn, calls = flaky(LLMCallError(kind, "nope", status=400))
    with pytest.raises(GatewayError) as exc:
        await gateway(t).call(fn)
    assert calls["n"] == 1 and t.sleeps == [] and exc.value.kind == kind


async def test_invalid_key_is_fatal_and_disables_provider():
    t = FakeTime()
    gw = gateway(t)
    fn, calls = flaky(LLMCallError(ErrorKind.AUTH, "API key not valid", status=400))
    with pytest.raises(GatewayError) as exc:
        await gw.call(fn)
    assert exc.value.permanent and calls["n"] == 1 and not gw.available


async def test_server_delay_longer_than_max_wait_gives_up_instead_of_blocking():
    t = FakeTime()
    fn, calls = flaky(LLMCallError(ErrorKind.RATE_LIMIT, "quota", status=429, retry_after=600.0))
    with pytest.raises(GatewayError, match="demande d'attendre"):
        await gateway(t, retry=RetryConfig(max_wait_seconds=90.0)).call(fn)
    assert calls["n"] == 1 and t.sleeps == []


async def test_total_deadline_is_respected():
    t = FakeTime()
    errors = [LLMCallError(ErrorKind.RATE_LIMIT, "q", status=429, retry_after=60.0)] * 10
    fn, calls = flaky(*errors)
    with pytest.raises(GatewayError):
        await gateway(t, retry=RetryConfig(max_attempts=10, max_wait_seconds=90, total_deadline_seconds=100)).call(fn)
    assert sum(t.sleeps) <= 100 and calls["n"] <= 2


async def test_proactive_pacing_stays_under_requests_per_minute():
    t = FakeTime()
    gw = gateway(t, rpm=3)
    fn, _ = flaky()
    for _ in range(3):
        await gw.call(fn)
    assert t.sleeps == []  # 3 appels : dans le quota
    start = t.now
    await gw.call(fn)  # le 4e doit attendre la fin de la fenêtre glissante de 60 s
    assert t.now - start >= 60.0 and len(t.sleeps) == 1
    assert gw.stats["waited_seconds"] >= 60.0


async def test_429_halves_cadence_then_recovers_after_successes():
    t = FakeTime()
    gw = gateway(t, rpm=8)
    fn, _ = flaky(LLMCallError(ErrorKind.RATE_LIMIT, "q", status=429, retry_after=1.0))
    await gw.call(fn)
    assert gw.rpm == pytest.approx(4.0 + 0.5)  # divisée par 2, puis +0,5 après le succès du 2e essai
    ok, _ = flaky()
    for _ in range(20):
        await gw.call(ok)
        t.now += 61  # laisse la fenêtre se vider
    assert gw.rpm == 8  # remontée progressive jusqu'au plafond configuré


async def test_pause_requested_by_server_is_shared_by_queued_calls():
    t = FakeTime()
    gw = gateway(t, concurrency=2)
    started: list[float] = []

    async def first():
        if not started:
            started.append(t.now)
            raise LLMCallError(ErrorKind.RATE_LIMIT, "q", status=429, retry_after=30.0)
        return "ok"

    async def second():
        started.append(t.now)
        return "second"

    results = await asyncio.gather(gw.call(first), gw.call(second))
    assert sorted(results) == ["ok", "second"]
    # la 2e requête (déjà en attente) n'a pas été envoyée pendant la pause de 30 s demandée par le serveur
    assert min(started[1:]) - started[0] >= 30.0


async def test_unnormalized_exception_becomes_gateway_error_without_retry():
    t = FakeTime()

    async def boom():
        raise RuntimeError("inattendu")

    with pytest.raises(GatewayError, match="RuntimeError"):
        await gateway(t).call(boom)
    assert t.sleeps == []


# --------------------------------------------------------------------------- normalisation des erreurs Gemini
class FakeAPIError(Exception):
    def __init__(self, code, status, message, details=None, headers=None):
        self.code, self.status, self.message = code, status, message
        self.details = {"error": {"code": code, "message": message, "status": status, "details": details or []}}
        self.response = type("R", (), {"headers": headers or {}})()


QUOTA_MINUTE = {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [{"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                                "quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]}  # fmt: skip
QUOTA_DAY = {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
             "violations": [{"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                             "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}  # fmt: skip
RETRY_34 = {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "34s"}


def test_gemini_429_per_minute_reads_server_retry_delay():
    err = normalize_gemini_error(FakeAPIError(429, "RESOURCE_EXHAUSTED", "You exceeded your current quota", [QUOTA_MINUTE, RETRY_34]))
    assert err.kind == ErrorKind.RATE_LIMIT and err.retry_after == 34.0


def test_gemini_429_per_day_is_not_retryable_kind():
    err = normalize_gemini_error(FakeAPIError(429, "RESOURCE_EXHAUSTED", "quota", [QUOTA_DAY, RETRY_34]))
    assert err.kind == ErrorKind.DAILY_QUOTA


def test_gemini_429_falls_back_to_retry_after_header():
    err = normalize_gemini_error(FakeAPIError(429, "RESOURCE_EXHAUSTED", "slow down", headers={"retry-after": "12"}))
    assert err.kind == ErrorKind.RATE_LIMIT and err.retry_after == 12.0


@pytest.mark.parametrize(
    "code, status, kind",
    [(503, "UNAVAILABLE", ErrorKind.OVERLOADED), (500, "INTERNAL", ErrorKind.OVERLOADED), (504, "DEADLINE_EXCEEDED", ErrorKind.TIMEOUT),
     (400, "INVALID_ARGUMENT", ErrorKind.BAD_REQUEST), (404, "NOT_FOUND", ErrorKind.BAD_REQUEST), (403, "PERMISSION_DENIED", ErrorKind.AUTH)],
)  # fmt: skip
def test_gemini_status_mapping(code, status, kind):
    assert normalize_gemini_error(FakeAPIError(code, status, "x")).kind == kind


def test_gemini_invalid_key_real_payload_is_auth():
    """Payload réel observé avec une clé invalide : HTTP 400 INVALID_ARGUMENT + ErrorInfo.reason = API_KEY_INVALID."""
    info = {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID", "domain": "googleapis.com"}
    assert normalize_gemini_error(FakeAPIError(400, "INVALID_ARGUMENT", "API key not valid.", [info])).kind == ErrorKind.AUTH


def test_parse_retry_delay_formats():
    assert parse_retry_delay("34s") == 34.0 and parse_retry_delay("34.5s") == 34.5 and parse_retry_delay("500ms") == 0.5
    assert parse_retry_delay(12) == 12.0 and parse_retry_delay("n/a") is None and parse_retry_delay(None) is None


def test_next_pacific_midnight_is_after_now_with_margin():
    now = datetime(2026, 11, 24, 18, 0, tzinfo=UTC)  # 10 h à Los Angeles (PST)
    reset = next_pacific_midnight(now)
    assert reset == datetime(2026, 11, 25, 8, 2, tzinfo=UTC)  # minuit PST = 08:00 UTC, + 2 min de marge
