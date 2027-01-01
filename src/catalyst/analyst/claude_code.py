"""Claude Code installé sur ce PC, interrogé en mode non interactif (`claude -p`) : forfait Claude, aucune clé API.

- La connexion `/login` n'est utilisée que si aucune variable d'environnement ne la prend de vitesse : en mode `-p`, une
  ANTHROPIC_API_KEY présente (le .env du bot en contient peut-être une) est TOUJOURS utilisée, donc facturée. On la retire.
- `--bare` ignore la connexion au forfait : on isole l'appel autrement (`--safe-mode`, `--strict-mcp-config`, dossier vide).
- Les textes viennent de communiqués externes : Claude n'a aucun outil (`--tools ""`), donc ni fichiers, ni commandes, ni web.
- Le prompt passe par l'entrée standard et les consignes par un fichier : sous Windows, `claude` peut être un script .cmd
  qui abîme les guillemets des arguments. Le schéma JSON est donc dans le prompt ; le workflow valide la réponse.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from catalyst.analyst.backends import LLMResult, schema_instructions
from catalyst.analyst.gateway import ErrorKind, LLMCallError
from catalyst.config import AnalystConfig

log = logging.getLogger(__name__)

RECHECK_SECONDS = 3600.0  # limite du forfait ou connexion expirée : nouvel essai dans une heure, le secours répond entre-temps
# Identifiants prioritaires sur le forfait, réglages d'une session Claude Code parente, et secrets dont Claude n'a pas besoin
_DROP_ENV = re.compile(r"^(ANTHROPIC_|CLAUDE_CODE_USE_|CLAUDECODE$|GEMINI_API_KEY$|GOOGLE_API_KEY$|DISCORD_WEBHOOK_URL$)", re.I)
_LIMIT_RE = re.compile(r"hit your .*limit|usage limit|usage credits|credit balance", re.I)
_AUTH_RE = re.compile(r"not logged in|log ?in\b|authenticat|sign(?:ed)? in|unauthorized|oauth", re.I)
_OVERLOAD_RE = re.compile(r"overloaded|temporarily limiting|\b(?:429|5\d\d)\b", re.I)
_NETWORK_RE = re.compile(r"connection|network|unable to connect|timed? ?out", re.I)


def find_claude(command: str) -> str | None:
    """Chemin complet de `claude` (indispensable sous Windows pour lancer un .cmd), ou None s'il n'est pas installé."""
    found = shutil.which(command)
    if found is None and command == "claude":  # installé, mais pas encore dans le PATH de ce terminal
        found = shutil.which("claude", path=str(Path.home() / ".local" / "bin"))
    return found


def classify(message: str) -> LLMCallError:
    text = message.strip()[:300] or "échec sans message"
    if _LIMIT_RE.search(text):
        return LLMCallError(ErrorKind.DAILY_QUOTA, text, retry_after=RECHECK_SECONDS)
    if _AUTH_RE.search(text):
        return LLMCallError(ErrorKind.AUTH, text, retry_after=RECHECK_SECONDS)
    if "unknown option" in text:
        return LLMCallError(ErrorKind.BAD_REQUEST, f"Claude Code trop ancien, lancer `claude update` ({text})")
    if _OVERLOAD_RE.search(text):
        return LLMCallError(ErrorKind.OVERLOADED, text)
    if _NETWORK_RE.search(text):
        return LLMCallError(ErrorKind.NETWORK, text)
    return LLMCallError(ErrorKind.OTHER, text)


def read_output(stdout: str, stderr: str, model: str) -> LLMResult:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):  # option refusée, plantage : le message est du texte
        raise classify(stderr or stdout)
    text = str(data.get("result") or "")
    if data.get("is_error") or data.get("subtype") != "success":
        raise classify(text or str(data.get("subtype")))
    if data.get("stop_reason") == "refusal":
        raise LLMCallError(ErrorKind.BLOCKED, "refus du modèle")
    if not text.strip():
        raise LLMCallError(ErrorKind.EMPTY, "réponse vide")
    return LLMResult(text=text, model=f"claude-code/{model}")


async def _kill(proc: asyncio.subprocess.Process) -> None:
    """Arrête l'appel lancé par le bot. Sous Windows, tuer le .cmd laisserait tourner son processus enfant."""
    if proc.returncode is not None:
        return
    if sys.platform == "win32":
        await asyncio.to_thread(subprocess.run, ["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.kill()
    await proc.wait()


class ClaudeCodeBackend:
    name = "claude_code"
    supports_search = False

    def __init__(self, cfg: AnalystConfig, executable: str):
        self.cfg = cfg.claude_code
        self.executable = executable

    def model_for(self, role: str) -> str:
        return self.cfg.models.get(role) or self.cfg.models["analyst"]

    def adapt_to_error(self, error_message: str) -> bool:
        return False

    async def generate(
        self, role: str, *, system: str, user: str, schema: dict | None = None, search: bool = False, max_tokens: int = 8000
    ) -> LLMResult:
        model = self.model_for(role)
        prompt = user + (schema_instructions(schema) if schema is not None else "")
        env = {k: v for k, v in os.environ.items() if not _DROP_ENV.match(k)}
        with tempfile.TemporaryDirectory(prefix="catalyst-", ignore_cleanup_errors=True) as folder:
            system_file = Path(folder) / "consignes.txt"
            system_file.write_text(system, encoding="utf-8")
            args = [
                "-p", "--model", model, "--effort", self.cfg.effort.get(role, "low"), "--output-format", "json",
                "--system-prompt-file", str(system_file), "--tools", "", "--strict-mcp-config", "--safe-mode", "--no-session-persistence",
            ]  # fmt: skip
            try:
                proc = await asyncio.create_subprocess_exec(
                    self.executable, *args, cwd=folder, env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )  # fmt: skip
            except OSError as exc:
                raise LLMCallError(ErrorKind.OTHER, f"Claude Code ne démarre pas : {exc}") from exc
            try:
                out, err = await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")), self.cfg.timeout_seconds)
            except TimeoutError as exc:
                raise LLMCallError(ErrorKind.TIMEOUT, f"pas de réponse en {self.cfg.timeout_seconds:.0f} s") from exc
            finally:
                await _kill(proc)
        return read_output(out.decode("utf-8", "replace"), err.decode("utf-8", "replace"), model)
