"""Voie rapide : en séance, un seul appel IA relit les faits ET décide, au lieu de deux à cinq appels l'un après l'autre.

Le contrôle reste le même que dans la validation normale : chaque fait exige une citation, et c'est le code qui la cherche dans le texte
(`verify.apply_fact_check`). L'analyse complète part après l'alerte.
"""

from __future__ import annotations

import json
from typing import Any

from catalyst.demo.agent import DECISION_SCHEMA, SYSTEM, Decision
from catalyst.verify import FACTS_SCHEMA, FACTS_SYSTEM, FactCheck, build_facts_prompt


class FastVerdict(Decision, FactCheck):
    bruit: bool

    def decision(self) -> Decision:
        return Decision.model_validate(self.model_dump(include=set(Decision.model_fields)))


FAST_SCHEMA: dict = {
    "type": "object",
    "properties": {**FACTS_SCHEMA["properties"], "bruit": {"type": "boolean"}, **DECISION_SCHEMA["properties"]},
    "required": [*FACTS_SCHEMA["required"], "bruit", *DECISION_SCHEMA["required"]],
    "additionalProperties": False,
}

FAST_SYSTEM = f"""Tu as deux tâches, dans une seule réponse courte. Chaque seconde compte : pas de texte en dehors des champs demandés.

TÂCHE 1, champs faits, deja_annoncee et citation_deja_annoncee.
{FACTS_SYSTEM}

TÂCHE 2, champs bruit, action, qualite, duree et raison. Ici, utilise aussi les données de marché.
{SYSTEM}
- bruit : true si la nouvelle ne mérite pas l'attention d'un trader (communication sans effet, formalité, effet mineur pour cette société).
Si la tâche 1 contredit un fait ou n'en confirme pas un, action vaut PASSER."""


def build_fast_prompt(claims: dict[str, str], facts: dict[str, Any], text: str) -> str:
    market = json.dumps(facts, ensure_ascii=False, indent=1, default=str)
    return f"Données de marché (tâche 2) :\n{market}\n\n{build_facts_prompt(claims, text)}"
