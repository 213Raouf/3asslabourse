# Golden set (extraction)

Communiqués **synthétiques** (sociétés et tickers fictifs) qui couvrent les cas difficiles : français, devises,
« jusqu'à », options, lettre d'intention, soumissionnaire privilégié, cible d'acquisition, financement dilutif,
cotations multiples.

À enrichir avec de **vrais** communiqués annotés à la main (objectif : ~50), en gardant le même format :
`title`, `body`, `published` (ISO 8601), `source`, `expected` (seuls les champs présents sont évalués).

```bash
catalyst eval-extract --dir tests/fixtures/golden          # règles seules
catalyst eval-extract --dir tests/fixtures/golden --llm    # règles + LLM configuré
```
