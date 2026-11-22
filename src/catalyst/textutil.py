"""Normalisation de texte partagée (accents, espaces, casse)."""

from __future__ import annotations

import hashlib
import re
import unicodedata

_WS = re.compile(r"\s+")
_NON_ALNUM = re.compile(r"[^a-z0-9 ]+")


def strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_ws(text: str) -> str:
    """Espaces insécables et multiples -> un seul espace."""
    return _WS.sub(" ", text.replace(" ", " ").replace(" ", " ")).strip()


def fold(text: str) -> str:
    """Minuscules, sans accents, espaces normalisés (pour la recherche de mots-clés)."""
    folded = strip_accents(text).lower()
    folded = folded.replace("’", "'").replace("‘", "'")
    return normalize_ws(folded)


def normalize_title(title: str) -> str:
    return normalize_ws(_NON_ALNUM.sub(" ", fold(title)))


def title_hash(title: str) -> str:
    return hashlib.sha1(normalize_title(title).encode("utf-8")).hexdigest()


_COMPANY_SUFFIXES = re.compile(
    r"\b(inc|incorporated|corp|corporation|ltd|limited|ltee|plc|llc|lp|co|company|sa|se|ag|nv|holdings?|"
    r"group|groupe|the|le|la|les)\b"
)


def normalize_company(name: str) -> str:
    base = normalize_title(name)
    base = _COMPANY_SUFFIXES.sub(" ", base)
    return normalize_ws(base)
