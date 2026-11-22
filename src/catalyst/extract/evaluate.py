"""Évaluation de l'extraction sur un « golden set » de communiqués annotés à la main.

À relancer avant tout changement de regex, de prompt ou de modèle : c'est le test de non-régression.
Format d'un fichier JSON : {"title", "body", "published" (ISO), "source", "expected": {champ: valeur}}.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from catalyst.extract.deterministic import parse, rules_extraction
from catalyst.extract.llm import LLMExtractor
from catalyst.extract.validate import build_catalyst
from catalyst.models import Catalyst, NewsItem
from catalyst.timeutil import parse_iso, utcnow

FIELDS = [
    "ticker", "exchange", "event_type", "monetary_value", "currency", "duration_months",
    "firmness", "dilution_flag", "offer_price_per_share",
]  # fmt: skip


@dataclass
class GoldenCase:
    name: str
    news: NewsItem
    expected: dict


@dataclass
class EvalResult:
    per_field: dict[str, tuple[int, int]] = field(default_factory=dict)  # champ -> (corrects, total)
    failures: list[str] = field(default_factory=list)

    def accuracy(self, name: str) -> float | None:
        ok, total = self.per_field.get(name, (0, 0))
        return ok / total if total else None


def load_golden(directory: str | Path) -> list[GoldenCase]:
    cases = []
    for path in sorted(Path(directory).glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        news = NewsItem(
            source=data.get("source", "golden"),
            title=data["title"],
            body=data.get("body", ""),
            summary=data.get("summary", ""),
            t_published=parse_iso(data.get("published")),
            t_seen=utcnow(),
        )
        cases.append(GoldenCase(name=path.stem, news=news, expected=data.get("expected", {})))
    return cases


def actual_value(cat: Catalyst, name: str):  # noqa: ANN201
    if name == "ticker":
        return cat.listing.symbol if cat.listing else None
    if name == "exchange":
        return cat.listing.exchange if cat.listing else None
    value = getattr(cat, name)
    return value.value if hasattr(value, "value") else value


def matches(name: str, expected, actual) -> bool:  # noqa: ANN001
    if expected is None or actual is None:
        return expected is None and actual is None
    if name in {"monetary_value", "offer_price_per_share", "duration_months"}:
        return abs(float(actual) - float(expected)) <= 0.01 * max(abs(float(expected)), 1e-9)
    return actual == expected


async def evaluate(cases: list[GoldenCase], priority: list[str], llm: LLMExtractor | None = None) -> EvalResult:
    result = EvalResult()
    for case in cases:
        det = parse(case.news)
        rules = rules_extraction(det, priority)
        llm_out = await llm.extract(case.news, case.news.text) if llm else None
        cat = build_catalyst(
            case.news, det, llm_out, priority=priority, llm_name=getattr(llm, "name", None),
            llm_attempted=llm is not None, rules_confidence=rules.confidence,
        )  # fmt: skip
        for name in FIELDS:
            if name not in case.expected:
                continue
            ok, total = result.per_field.get(name, (0, 0))
            actual = actual_value(cat, name)
            good = matches(name, case.expected[name], actual)
            result.per_field[name] = (ok + int(good), total + 1)
            if not good:
                result.failures.append(f"{case.name}: {name} attendu={case.expected[name]!r} obtenu={actual!r}")
    return result


def format_eval(result: EvalResult) -> str:
    lines = ["| Champ | Précision |", "|---|---|"]
    for name in FIELDS:
        if name in result.per_field:
            ok, total = result.per_field[name]
            lines.append(f"| {name} | {ok}/{total} ({ok / total * 100:.0f} %) |")
    if result.failures:
        lines += ["", "Échecs :", *[f"- {f}" for f in result.failures]]
    return "\n".join(lines)
