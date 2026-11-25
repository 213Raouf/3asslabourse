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

Optionnel, pour l'analyste IA (Gemini et/ou Claude) et l'extracteur Claude :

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

Chaque alerte commence par un **verdict en une ligne** (🟢 À REGARDER MAINTENANT · 🟠 À SURVEILLER) puis
**les 4 feux, à lire dans l'ordre** :

1. **Capitalisation** : sous 300 M$, une seule nouvelle peut faire bouger le titre de plusieurs dizaines de % ; au-dessus de 10 G$, presque jamais.
2. **Halt** : « EN COURS (T1 = nouvelle en attente) » = la bourse a gelé le titre pour diffuser la nouvelle. Signal fort sur une petite cap.
3. **Réaction** : variation depuis la publication (en % et en ATR) et volume relatif. Sous 1× la normale quelques minutes après : le marché s'en désintéresse.
4. **Liquidité** : volume quotidien moyen en $ (peut-on entrer et sortir sans bouger le prix ?).

| Niveau | Signification | Notifié |
|---|---|---|
| **A** 🟢 | nouvelle grosse pour la taille de la société + **fraîche** + réaction confirmée (**halt** ou RVOL ≥ 3×) + liquidité suffisante + aucune donnée critique douteuse. Validation chiffrée exigée, sauf pour les approbations réglementaires (`tiers.a_without_monetary_model`) | oui |
| **B** 🟠 | matériel, mais une condition manque ; la section « Pourquoi pas niveau A » dit laquelle | oui (réglable : `notifier.min_tier`) |
| **C** ⚪ | journalisé seulement — sert à mesurer les opportunités manquées | non |

Messages envoyés pour une alerte :

| Message | Contenu |
|---|---|
| 1. Alerte | verdict, 4 feux, catalyseur, taille de la nouvelle, prix, plan paper trading |
| 2. Prompt Grok | vérification sociale sur X (appui long › Copier sur mobile) |
| 3. **Analyse IA** (1 à 3 min) | un workflow de 3 agents (voir ci-dessous) explique : **le signe, comment l'interpréter, comment ce type de cas est géré par les traders, les pièges, ce qui invaliderait la lecture**. Son avis est affiché à côté du niveau du bot, **il ne le modifie jamais** (le score reste déterministe et rejouable) |
| 🔁 Suivi | alerte reçue hors séance : nouveau message 6 min après l'ouverture ; alerte pendant un halt : 5 min après la reprise (même en après-marché) |
| ⏸ Pré-alerte halt | halt US « nouvelle en attente » (T1, T2, T12, H10) sur une société < 300 M$ : souvent quelques minutes **avant** le communiqué |

### L'analyste IA : 3 agents plutôt qu'une requête

```
dossier (code, 0 appel IA) ─► ① FILTRE ─► ② CHERCHEUR ─► ③ ANALYSTE ─► message Discord
  autonomie financière,        écarte le     recherche web    synthèse structurée
  historique, presse           bruit (1 appel) sourcée         (signe, pièges, gestion…)
```

- **Dossier** (collecté par du code, sans quota IA) : trésorerie, dette et **autonomie calculée en mois** (une biotech avec 6 mois de cash va probablement émettre des actions), annonces précédentes de la société dans la base, titres de presse.
- **① Filtre** (modèle léger) : sépare le signal du bruit et formule ≤ 3 questions. Si c'est du bruit, le workflow s'arrête là (1 appel au lieu de 2-3) et envoie un court « 🧹 Filtre IA ». **Les alertes de niveau A ne sont jamais coupées.**
- **② Chercheur** : recherche web sourcée, **seulement si un fournisseur la propose** (Claude : oui ; Gemini : option payante, voir ci-dessous). Séparé de l'analyste car recherche web et sortie JSON stricte ne se combinent pas de façon fiable.
- **③ Analyste** : lit tout et rend l'analyse. Sans recherche web, il le dit et liste ce que **vous** devez vérifier vous-même.
- Chaque étape a son repli : si le fournisseur principal tombe (quota, panne), le suivant prend le relais ; si le filtre échoue, l'analyse continue sans lui ; si tout échoue, l'alerte (déjà envoyée) n'est pas affectée.

**Fournisseurs** (`analyst.providers` dans `config/settings.yaml`, le premier utilisable est le principal) :

| | Clé dans `.env` | Recherche web | Remarques |
|---|---|---|---|
| **Gemini** | `GEMINI_API_KEY` ([AI Studio](https://aistudio.google.com/api-keys)) | non sur le plan gratuit (`gemini.google_search: true` avec la facturation) | plan gratuit : limites par minute **et** par jour, par modèle |
| **Claude** | `ANTHROPIC_API_KEY` | oui | secours ou principal |

**Limites de débit (plan gratuit Gemini)** : une limite par minute ne fait jamais planter le bot.
1. **Cadence proactive** : `gemini.requests_per_minute` (5 par défaut, à ajuster d'après [aistudio.google.com/rate-limit](https://aistudio.google.com/rate-limit)) : les appels sont espacés pour rester sous la limite ; un 429 réduit la cadence de moitié, elle remonte ensuite.
2. **Attente et nouvelle tentative** sur 429 / 503 / délai dépassé / erreur réseau : on attend le `retryDelay` indiqué par le serveur (sinon backoff exponentiel + jitter), 4 essais maximum, attente maximale 90 s par essai et 300 s au total (`analyst.retry`). L'attente est partagée : les appels en file patientent aussi.
3. **Quota du jour épuisé** : inutile d'attendre. Gemini est mis de côté jusqu'à minuit (heure du Pacifique) et Claude, s'il est configuré, prend le relais.
4. **Clé invalide ou requête incorrecte** : une seule tentative, jamais de répétition.
5. File d'attente plafonnée (`analyst.max_pending`) ; le retry intégré du SDK est désactivé pour ne pas se cumuler avec le nôtre.

Vérifier la configuration avec un appel minimal par modèle (quota quasi nul) :

```bash
.venv/bin/catalyst ai-check
```

`--no-ai` coupe tout l'analyste. Sans aucune clé, le bot tourne normalement et l'indique au démarrage.

Types d'événements distingués (le **titre** est lu en premier ; le paragraphe « À propos » et les mentions légales
sont ignorés) : approbation réglementaire réelle ≠ étape réglementaire (désignation, accord sur un protocole,
« subject to FDA approval ») ≠ vote d'actionnaires sur un deal connu ≠ opération sur le capital (regroupement d'actions,
conférences) ≠ lettre d'activiste. Pour les événements sans montant (approbation, vote…), aucun « montant » n'est affiché.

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

Coûts : en mode `rules` (défaut), l'extraction est gratuite. L'analyste IA n'est appelé que pour les alertes A/B envoyées : gratuit sur le plan gratuit de Gemini (dans ses limites),
de l'ordre de quelques dizaines de centimes par alerte avec Claude Opus et recherche web. `anthropic` utilise `claude-haiku-5-5` (modèle léger,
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
  notify/               Discord (verdict + 4 feux, suivi, pré-alerte halt), prompt Grok, mise en forme française
  analyst/              workflow IA à 3 agents (filtre, chercheur, analyste) ; backends Gemini et Claude ; gateway (limites de débit, retries) ; dossier de données
  outcomes/             suivi des résultats, rapport
  backtest/             rejeu des seuils
  pipeline.py, cli.py   orchestrateur et ligne de commande
tests/                  127 tests hors-ligne (+ fixtures/golden)
examples/               communiqué et données de marché fictifs pour la démo
```

```bash
.venv/bin/python -m pytest
```
