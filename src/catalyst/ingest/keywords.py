"""Filtre gratuit de premier niveau : mots-clés déclencheurs, signaux de dilution, bruit exclu."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from catalyst.config import KeywordConfig
from catalyst.textutil import fold


def _compile(words: list[str]) -> list[tuple[str, re.Pattern[str]]]:
    compiled = []
    for word in words:
        folded = fold(word)
        if not folded:
            continue
        # frontières de mot souples : « contracts », « acquisitions » passent aussi
        pattern = re.compile(r"(?<![a-z0-9])" + re.escape(folded) + r"(?:s|es)?(?![a-z0-9])")
        compiled.append((word, pattern))
    return compiled


@dataclass
class KeywordResult:
    triggers: list[str] = field(default_factory=list)
    dilution: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return bool(self.triggers) and not self.excluded

    def hits(self) -> list[str]:
        return [*self.triggers, *(f"dilution:{d}" for d in self.dilution), *(f"exclude:{e}" for e in self.excluded)]


class KeywordFilter:
    def __init__(self, cfg: KeywordConfig):
        self._triggers = _compile(cfg.triggers)
        self._dilution = _compile(cfg.dilution)
        self._exclude = _compile(cfg.exclude)

    def match(self, text: str) -> KeywordResult:
        folded = fold(text)
        return KeywordResult(
            triggers=[w for w, p in self._triggers if p.search(folded)],
            dilution=[w for w, p in self._dilution if p.search(folded)],
            excluded=[w for w, p in self._exclude if p.search(folded)],
        )
