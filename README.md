# Catalyst Radar

Pipeline **Human-in-the-Loop** qui surveille les fils de presse officiels (TSX, TSXV, NASDAQ, NYSE), qualifie
chiffres à l'appui l'asymétrie d'un catalyseur (contrat, OPA, approbation…), et t'envoie sur Discord une
alerte résumée avec un **prompt prêt à coller dans Grok** pour la vérification sociale. La décision, le stop
et l'exécution restent manuels (paper trading d'abord).

> Outil d'aide à la décision, pas un conseil financier. Aucun ordre n'est passé automatiquement.

## Le pipeline

```
Flux RSS officiels ─► 1. Ingestion + dédup ─► 2. Extraction vérifiée ─► 3. Moteur quant ─► Niveau A/B/C ─► Discord
 (CNW, GlobeNewswire,    (code, 0 $)            (regex → LLM optionnel       (Python pur)              │  + prompt Grok
  PR Newswire, halts)                            → validateur)                                         ▼
                 └──────────────────── SQLite : TOUT est journalisé (mode shadow) ◄──────────── 4-5. Toi : Grok + décision
                                                     │
                                   Suivi des résultats · rapport · rejeu des seuils
```

**Isolation des contextes** : le LLM ne voit que le texte du communiqué (jamais de prix) ; le moteur
quantitatif ne voit que le catalyseur vérifié (jamais le texte brut).

## Ce que le MVP règle par rapport au brouillon

| Faiblesse | Réponse dans le code |
|---|---|
| Ratio contrat / capitalisation simpliste | `quant/materiality.py` : valeur **annualisée**, ratio aux **revenus TTM**, impact implicite sur les bénéfices (marge sectorielle explicite), **fermeté** (définitif / « jusqu'à » / lettre d'intention / soumissionnaire privilégié), pénalité de **dilution** ; prime offerte pour les cibles d'OPA |
| Extraction LLM non fiable | `extract/` : regex d'abord ; le LLM (optionnel) est **contrôlé** : montant ancré dans le texte, ticker du communiqué prioritaire, fermeté la plus prudente, nom de société comparé à la fiche boursière |
| Données de marché peu fiables | chaque mesure porte un **drapeau de qualité** affiché dans l'alerte (prix retardé, revenus manquants, taux de change statique…) ; interface `MarketDataProvider` remplaçable |
| RVOL approximatif | `quant/rvol.py` : volume cumulé comparé au **même moment** des séances précédentes (barres 1 min), sinon courbe en U signalée ; N/A hors séance et en halt |
| Halts | `market/halts.py` : avis CIRO captés sur le fil CNW + flux officiel Nasdaq Trader ; **sans source, le statut reste « inconnu »**, jamais « non » |
| « Priced-in » à +10 % | `quant/priced_in.py` : mouvement **depuis l'heure de publication, en ATR** pré-annonce ; pour une OPA, écart restant vs le prix d'offre |
| Pas de validation historique | `outcomes/` + `backtest/` : rendements à +15 min, +60 min, clôture, +1 j, +5 j (avec MFE/MAE) pour **chaque** signal, y compris non alertés ; rapport de faux positifs / manqués ; **rejeu** de l'historique avec de nouveaux seuils |

## Installation

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -e ".[dev]"
```

Optionnel, pour l'extracteur Claude :

```bash
.venv/bin/pip install -e ".[llm]"
```

Copie `.env.example` en `.env` et renseigne au minimum `DISCORD_WEBHOOK_URL`
(Discord : Paramètres du salon › Intégrations › Webhooks).

## Démarrage rapide

1. Vérifier que les flux répondent depuis ta machine (les URL de `config/sources.yaml` sont à confirmer) :

```bash
.venv/bin/catalyst check-feeds
```

2. Démo hors-ligne sur un communiqué fictif, alerte affichée dans la console :

```bash
.venv/bin/catalyst --db data/demo.db inject examples/communique_contrat.txt --source cnw_fr --published 2026-06-10T14:00:00Z --market-json examples/market_abx.json --dry-run
```

3. Un cycle réel, alertes dans la console :

```bash
.venv/bin/catalyst run --once --dry-run
```

4. Surveillance continue avec alertes Discord (laisser tourner pendant les heures de marché) :

```bash
.venv/bin/catalyst run
```

## Lire une alerte

| Niveau | Signification | Notifié |
|---|---|---|
| **A** 🟢 | matériel + validé en chiffres + **frais** + activité confirmée (**halt** ou RVOL ≥ 3×) + liquidité suffisante + aucun drapeau grave | oui |
| **B** 🟠 | matériel, mais une donnée manque, est retardée ou non confirmée ; la section « Pourquoi pas niveau A » dit laquelle | oui (réglable : `notifier.min_tier`) |
| **C** ⚪ | journalisé seulement — sert à mesurer les opportunités manquées | non |

Les drapeaux ⛔ (ticker douteux, montant introuvable dans le texte, prix ou capitalisation manquants)
interdisent le niveau A. Le second message contient le prompt Grok : appui long › Copier sur mobile.

## La boucle de calibration (semaines 3-4)

```bash
.venv/bin/catalyst track
```

Mesure les résultats arrivés à échéance (déjà fait automatiquement toutes les 15 min par `run`).

```bash
.venv/bin/catalyst report --since 2026-11-01 --out data/rapport.md
```

Entonnoir, latence par flux, rendement par niveau et horizon, faux positifs, opportunités manquées.

```bash
.venv/bin/catalyst replay --horizon 1d
```

Après avoir modifié `config/thresholds.yaml` : quelles alertes auraient changé de niveau, et avec quels résultats.
`--reextract` rejoue aussi l'extraction après une amélioration des regex.

```bash
.venv/bin/catalyst eval-extract --dir tests/fixtures/golden
```

Précision de l'extraction champ par champ sur le golden set (ajouter `--llm` pour comparer avec le LLM).

## Configuration

| Fichier | Contenu |
|---|---|
| `config/sources.yaml` | flux RSS, intervalle de poll, flux des halts |
| `config/keywords.yaml` | mots-clés déclencheurs, signaux de dilution, bruit exclu (spam des cabinets d'avocats…) |
| `config/thresholds.yaml` | **tous** les seuils du moteur quant (rampes, fermeté, priced-in, RVOL, liquidité, niveaux) |
| `config/sector_margins.yaml` | marges supposées par secteur (hypothèse grossière, affichée dans l'alerte) |
| `config/settings.yaml` | extracteur (`rules` / `anthropic` / `ollama`), notification, délais de cotation, taux de change de repli |

Coûts : en mode `rules` (défaut), tout est gratuit. `anthropic` utilise `claude-haiku-5-5` (modèle léger,
de l'ordre de 0,0005 $ par communiqué filtré) ; `ollama` utilise un modèle local gratuit.

## Limites connues (à lire avant de faire confiance aux alertes)

- **URL des flux non vérifiées** : ce dépôt a été développé sans accès réseau aux fils de presse. Lance `catalyst check-feeds` d'abord.
- **Newsfile Corp** (très utilisé par les juniors TSXV/CSE) n'est pas encore configuré : URL RSS à trouver.
- **Halts canadiens** : détectés via les titres « CIRO Trading Halt - XXX » du fil CNW — format à confirmer sur de vrais avis.
- **yfinance** : non officiel, cotations canadiennes probablement retardées (~15 min), barres 1 min limitées à ~7 jours, revenus parfois absents.
- **Golden set synthétique** : 11 communiqués fictifs à 100 % ; la précision réelle sera plus basse. Ajoute de vrais communiqués annotés (objectif ~50).
- **Jours fériés** non gérés (une séance fériée apparaît sans transactions).
- **Extracteurs LLM** testés avec un client simulé uniquement ; à valider avec `eval-extract --llm`.
- SEDAR+ et EDGAR ne sont pas encore des sources de détection.

## Structure

```
config/                 seuils, sources, mots-clés, réglages
src/catalyst/
  ingest/               RSS, HTML → texte, mots-clés, déduplication
  extract/              regex (deterministic), LLM (llm), validateur, évaluation du golden set
  market/               yfinance, fournisseur statique, taux de change, halts
  quant/                ATR, RVOL, mesures pré-annonce, matérialité, priced-in, score A/B/C
  notify/               Discord, prompt Grok, mise en forme française
  outcomes/             suivi des résultats, rapport
  backtest/             rejeu des seuils
  pipeline.py, cli.py   orchestrateur et ligne de commande
tests/                  56 tests hors-ligne (+ fixtures/golden)
examples/               communiqué et données de marché fictifs pour la démo
```

```bash
.venv/bin/python -m pytest
```
