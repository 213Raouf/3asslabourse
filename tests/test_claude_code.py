"""Claude Code local : un faux `claude` enregistre ce qu'il reçoit et répond comme le vrai."""

from __future__ import annotations

import json
import os
import sys

import pytest

from catalyst.analyst import ErrorKind, LLMCallError
from catalyst.analyst.agents import build_analyst
from catalyst.analyst.backends import build_backend
from catalyst.analyst.claude_code import classify
from catalyst.config import AnalystConfig
from catalyst.store.db import Database

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="le faux exécutable est un script Unix")

FAKE = """#!{python}
import json, os, pathlib, sys, time
args = sys.argv[1:]
system = pathlib.Path(args[args.index("--system-prompt-file") + 1]).read_text(encoding="utf-8")
seen = dict(args=args, env=dict(os.environ), stdin=sys.stdin.buffer.read().decode("utf-8"), system=system, cwd=os.listdir("."))
pathlib.Path({log!r}).write_text(json.dumps(seen))
time.sleep({delay})
print({out!r})
sys.exit({code})
"""


@pytest.fixture
def fake(tmp_path):  # noqa: ANN001, ANN201
    def make(out: str, code: int = 0, delay: float = 0, timeout: float = 20):  # noqa: ANN202
        exe, seen = tmp_path / "claude", tmp_path / "vu.json"
        exe.write_text(FAKE.format(python=sys.executable, log=str(seen), out=out, code=code, delay=delay))
        exe.chmod(0o755)
        cfg = AnalystConfig(providers=["claude_code"], claude_code={"command": str(exe), "timeout_seconds": timeout})
        return cfg, lambda: json.loads(seen.read_text())

    return make


def _reply(result: str, **extra) -> str:  # noqa: ANN003
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": result, **extra})


async def test_call_uses_the_plan_and_gives_no_tools(fake, monkeypatch):
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "DISCORD_WEBHOOK_URL", "GEMINI_API_KEY"):
        monkeypatch.setenv(key, "secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "jeton-du-forfait")
    cfg, seen = fake(_reply('```json\n{"ok": true}\n```'))
    backend = build_backend("claude_code", cfg)
    result = await backend.generate("triage", system="Consignes « é »", user='Texte "cité" & é', schema={"type": "object"})
    got = seen()
    assert "ok" in result.text and result.model == "claude-code/haiku"
    assert "secret" not in got["env"].values() and got["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "jeton-du-forfait"
    assert got["args"][got["args"].index("--tools") + 1] == "" and "--bare" not in got["args"]
    assert got["stdin"].startswith('Texte "cité" & é') and '"type": "object"' in got["stdin"]
    assert got["system"] == "Consignes « é »" and got["cwd"] == ["consignes.txt"]
    assert os.environ["ANTHROPIC_API_KEY"] == "secret"  # le bot, lui, garde ses clés


async def test_self_test_passes_through_the_whole_workflow(fake):
    cfg, _ = fake(_reply('{"ok": true}'))
    rows = await build_analyst(cfg, Database(":memory:")).self_test()
    assert [(r[0], r[1], r[2]) for r in rows] == [("claude_code", "haiku", True), ("claude_code", "sonnet", True)]


async def test_not_logged_in_sets_it_aside_for_an_hour(fake):
    out = json.dumps({"subtype": "success", "is_error": True, "result": "Not logged in · Please run /login"})  # sortie réelle
    cfg, _ = fake(out, code=1)
    workflow = build_analyst(cfg, Database(":memory:"))
    rows = await workflow.self_test()
    gateway = workflow.providers[0][1]
    assert not rows[0][2] and "AUTH" in rows[0][3] and not gateway.available
    assert gateway.disabled_until.year < 9999  # on réessaiera, sans redémarrer le bot


async def test_timeout_stops_the_process(fake):
    cfg, _ = fake(_reply("x"), delay=30, timeout=1)
    with pytest.raises(LLMCallError) as err:
        await build_backend("claude_code", cfg).generate("triage", system="s", user="u")
    assert err.value.kind == ErrorKind.TIMEOUT


@pytest.mark.parametrize("message, kind", [
    ("You've hit your session limit · resets 3pm", ErrorKind.DAILY_QUOTA), ("You've hit your weekly limit", ErrorKind.DAILY_QUOTA),
    ("Server is temporarily limiting requests", ErrorKind.OVERLOADED), ("Login expired · Please run /login", ErrorKind.AUTH),
    ("error: unknown option '--safe-mode'", ErrorKind.BAD_REQUEST), ("Unable to connect to API", ErrorKind.NETWORK),
])  # fmt: skip
def test_errors(message, kind):
    assert classify(message).kind == kind


def test_absent_claude_is_skipped():
    assert build_backend("claude_code", AnalystConfig(claude_code={"command": "claude-introuvable"})) is None
