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

Optionnel, pour l'analyste IA par API (Gemini et/ou Claude ; inutile avec Claude Code) et l'extracteur Claude :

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

## Seules les informations validées alertent

Chaque nouvelle de niveau A ou B (société d'au moins 50 M$, 1 M$ échangé par jour) est contrôlée avant d'être montrée (`verify.py`) :

| Contrôle | Comment | Si ça échoue |
|---|---|---|
| Source officielle | fil de presse officiel ou dépôt réglementaire | rejetée |
| Récente | date de publication connue, 24 h au plus | rejetée |
| Jamais annoncée | même titre, ou même type et même montant, depuis 90 jours dans la base ; même titre dans Google Actualités | rejetée |
| Bonne société | nom du communiqué comparé à la fiche boursière | rejetée, ou à confirmer si le nom n'a pas pu être comparé |
| Faits du texte | l'IA recopie la phrase qui prouve chaque fait (société, type, montant, signature) ; le code vérifie que la phrase existe et contient le montant | contredit : rejetée ; non prouvé : à confirmer |
| Deuxième source | dépôt SEC avec le même titre ou le même montant (sociétés américaines) | signalé, pas bloquant : la SEC laisse 4 jours ouvrables |

- **✅ Confirmée** (tous les contrôles passent, et l'IA ou un dépôt SEC confirme) : alerte en direct. Elle dit si une deuxième source existe.
- **🟡 À confirmer** : jamais en direct, seulement dans le message du soir, avec ce qui manque.
- **Rejetée** : jamais montrée, gardée dans la base avec la raison.

Si l'IA est en panne ou absente, seules les nouvelles retrouvées dans un dépôt SEC partent en direct. Un événement à venir contredit par
son document est écarté ; s'il n'a pas pu être relu, il part avec la mention « À confirmer ».

Le message du soir « 📌 À analyser » (16 h 15 HE, en semaine) donne 5 titres au plus, classés, avec pourquoi, quoi vérifier et les liens.

Limite : un communiqué officiel prouve que la société l'affirme, pas que c'est vrai. Réglages : section `quality` de `config/settings.yaml`.

## Lire une alerte

Chaque alerte commence par un **verdict en une ligne** (🟢 À REGARDER MAINTENANT · 🟠 À SURVEILLER) puis
**les 4 feux, à lire dans l'ordre** :

1. **Capitalisation** : sous 300 M$, une seule nouvelle peut faire bouger le titre de plusieurs dizaines de % ; au-dessus de 10 G$, presque jamais.
2. **Halt** : « EN COURS (T1 = nouvelle en attente) » = la bourse a gelé le titre pour diffuser la nouvelle. Signal fort sur une petite cap.
3. **Réaction** : variation depuis la publication (en % et en ATR) et volume relatif. Sous 1× la normale quelques minutes après : le marché s'en désintéresse.
4. **Liquidité** : volume quotidien moyen en $ (peut-on entrer et sortir sans bouger le prix ?).

Chaque alerte se lit sur **deux axes** : la **certitude** (le scénario va-t-il se réaliser ?) et le **potentiel**
(combien peut-il rapporter ?). D'où quatre profils affichés sous le verdict :

| Profil | Lecture | Exemple |
|---|---|---|
| 🎯 **SÛR** | certitude ≥ 0,70 : on est presque sûr qu'il va se passer quelque chose, même si le gain est petit | rachat signé en espèces, titre sous le prix offert |
| ✅ **PROBABLE** | 0,50 à 0,70 : tendance documentée, pas une garantie | forte hausse confirmée après une nouvelle (dérive) |
| 🎲 **PARI** | incertain, mais gros potentiel | résultat d'essai clinique, approbation très attendue |
| · faible | ni sûr ni gros | — |

Les certitudes sont des estimations a priori (taux documentés, échantillon de novembre 2026), réglables dans
`thresholds.yaml` (`profile.base_certitude`) et à recalibrer avec `catalyst report`.

| Niveau | Signification | Notifié |
|---|---|---|
| **A** 🟢 | **profil SÛR uniquement** (`tiers.a_requires_sure_profile`), par deux chemins : ① **sûr et gros** : nouvelle grosse pour la taille de la société + **fraîche** + réaction confirmée (**halt** ou RVOL ≥ 3×) + liquidité suffisante + aucune donnée critique douteuse (ex. contrat ferme de 65 % des revenus annoncé pendant un halt) ; ② **sûr mais petit** : **arbitrage de fusion**, rachat signé payé en espèces, titre coté sous le prix offert, rendement ≥ 8 % par an d'ici la clôture annoncée (l'alerte chiffre aussi la perte si le deal échoue) | oui |
| **B** 🟠 | matériel mais incertain (profil PROBABLE ou PARI : approbation FDA, gros contrat sans halt…), une condition manque (la section « Pourquoi pas niveau A » dit laquelle), ou **réaction confirmée** par le scanner | oui (réglable : `notifier.min_tier`) |
| **C** ⚪ | journalisé seulement — sert à mesurer les opportunités manquées | non |

Messages envoyés pour une alerte :

| Message | Contenu |
|---|---|
| 1. Alerte | verdict, 4 feux, catalyseur, taille de la nouvelle, prix, plan paper trading |
| 2. Prompt Grok | vérification sociale sur X (appui long › Copier sur mobile) |
| 3. **Analyse IA** (1 à 3 min) | un workflow de 3 agents (voir ci-dessous) explique : **le signe, comment l'interpréter, comment ce type de cas est géré par les traders, les pièges, ce qui invaliderait la lecture**. Son avis est affiché à côté du niveau du bot, **il ne le modifie jamais** (le score reste déterministe et rejouable) |
| 🔁 Suivi | seulement si le niveau change ou si le titre baisse ; alerte reçue hors séance : nouveau message 6 min après l'ouverture ; alerte pendant un halt : 5 min après la reprise (même en après-marché) |
| ⏸ Pré-alerte halt | halt US « nouvelle en attente » (T1, T2, T12, H10) **ou halt CIRO (Canada)** sur une société < 300 M$ : souvent quelques minutes **avant** le communiqué |
| 📈 Réaction confirmée | **scanner** : action en forte hausse (≥ 8 %, volume ≥ 2,5× une séance normale, assez de $ échangés) **et** nouvelle lue par le bot (même écartée par le filtre) ou dépôt 8-K à la SEC qui l'explique. Dans la liste du soir (en direct avec `quality.live_movers: true`) |
| ⚠️ Reprise | bot arrêté ≥ 10 min (veille du PC, réseau) : indiqué dans le message du soir |

### 📅 Radar d'événements à venir

Le reste du bot réagit à ce qui vient de sortir ; le radar prévient **avant**. Il cherche dans chaque communiqué les dates
futures (« executing the agreement no later than January 6, 2027 »), et toutes les heures dans les **8-K de toutes les
sociétés américaines** (recherche plein texte de la SEC). Aucune liste de titres à remplir.

Tout est enregistré, mais seuls les événements **majeurs** alertent (`events/major.py`, réglable dans `settings.yaml`) :

- société d'au moins 300 M$, avec au moins 5 M$ échangés par jour ;
- et soit une décision réglementaire datée (FDA…) pour une société de 20 G$ ou moins ;
- soit un contrat, une audience ou une date limite dont le montant pèse au moins 5 % de la société, ou 1 G$ ;
- soit un contrat ou une condition **sans montant** que l'IA juge majeur (10 avis par jour au plus, un seul appel au modèle
  léger par événement ; fournisseurs de la section `analyst`, donc sans clé avec Claude Code, ou gratuit avec Gemini). Sans IA, le bot se sert des
  contrats passés : majeur si l'action y a bougé d'au moins 1,5 fois un jour normal (médiane sur 3 annonces ou plus).

Pour un contrat ou une date limite, l'alerte montre aussi les **contrats passés** de la société (titres de Google
Actualités sur un an, États-Unis et Canada) et la réaction de l'action, de la veille de l'annonce au lendemain, puis sur 5
séances. D'autres nouvelles peuvent être sorties les mêmes jours : c'est un indice, pas une preuve.

| Message | Quand |
|---|---|
| 📅 À venir | dès la découverte, si la date est à 45 jours ou moins (5 nouveautés par jour au plus) |
| ⏰ Rappel | à J-7 et J-1 |
| 🗓 Agenda | dimanche à 18 h HE (ou lundi si le bot était éteint) : les 14 prochains jours |

Chaque alerte donne la phrase source, la **tendance** (5 et 20 séances, moyenne 50 j, volume), les deux scénarios et quoi
faire pour éviter l'événement. **Le bot connaît la date, pas le résultat.**

```bash
.venv/bin/catalyst events --dry-run
```

`--all` affiche aussi les événements mineurs. Le premier passage lit environ 200 documents SEC (2 minutes).

Limites : les dépôts canadiens (SEDAR+) ne sont pas
lus, seulement les communiqués. Une réunion annoncée seulement dans un journal local s'ajoute à la main dans
`config/events.yaml`.

### 🧪 Trades démo : les nouvelles valent-elles le coup ?

Un agent IA lit chaque nouvelle **alertée** et décide d'acheter, de vendre à découvert ou de passer, avec une note de qualité
sur 100. L'ordre part sur un compte **fictif** [Alpaca](https://docs.alpaca.markets/us/docs/paper-trading), avec un stop et un objectif.

Le bloc (`src/catalyst/demo/`) est séparé : il lit la base du bot en lecture seule, écrit dans `data/trades_demo.db`, n'envoie
rien sur Discord et ne démarre pas sans clés. L'adresse du serveur démo est fixée dans le code : aucun ordre réel n'est possible.

1. Créer un compte « Paper Only » chez Alpaca (un courriel suffit) et générer les clés API du compte démo.
2. Les mettre dans `.env` : `ALPACA_PAPER_KEY` et `ALPACA_PAPER_SECRET`.
3. Vérifier, puis relancer le bot :

```bash
.venv/bin/catalyst demo check
.venv/bin/catalyst run
.venv/bin/catalyst demo report
```

- **Entrée** : tout de suite en séance, sinon 5 minutes après l'ouverture suivante. Prix limite, annulé après 10 minutes. Trop tard ou prix
  déjà parti : pas de trade (voir « Vitesse »).
- **Taille** : même risque pour chaque trade (100 $), 5 000 $ au plus. Ces règles sont fixes, l'IA ne les choisit pas.
- **Sortie** : stop, objectif, ou fin de la durée prévue par l'agent (séance, lendemain, 5 séances). Stop et objectif restent
  actifs chez Alpaca si le PC s'éteint ; la sortie à la fin de la durée demande que le bot tourne.
- **Limites** : titres américains seulement (une société canadienne est tradée si elle cite aussi une cotation américaine). Le compte
  fictif ignore les frais et l'effet de l'ordre sur le prix : les vrais résultats seraient un peu moins bons. Il faut au moins 30
  trades fermés avant de conclure quoi que ce soit.

### ⚡ Vitesse : décider avant que le mouvement soit fait

**Voie rapide.** Nouvelle notée A ou B pendant la séance : un seul appel IA relit les faits et décide (acheter, vendre, passer).
L'alerte part aussitôt, l'analyse complète suit. Les contrôles sont les mêmes que dans la voie normale : source, date, nouveauté,
société, et une citation du texte pour chaque fait. Sans réponse en 60 s, la voie normale prend le relais. Hors séance, rien ne
presse : toujours la voie normale.

**Trades démo annulés quand c'est trop tard :**

- la décision arrive plus de 3 minutes après la lecture d'une nouvelle sortie en séance (`demo.max_decision_seconds`) ;
- le prix a bougé de plus de 1 % depuis celui vu par l'IA (`demo.max_slippage_pct`) ;
- le titre a déjà fait au moins 2 fois son mouvement quotidien normal depuis la nouvelle, 5 fois pour une approbation FDA
  (`priced_in` dans `thresholds.yaml`).

**Chronomètre** : temps de chaque étape, trades annulés, et résultats selon la vitesse.

```bash
.venv/bin/catalyst speed
```

**Benzinga en direct.** Avec les clés Alpaca du compte démo, le bot reçoit aussi les titres de Benzinga à la seconde où Alpaca les
envoie (`benzinga_stream` dans `sources.yaml`). C'est un média, pas l'annonce officielle : un titre Benzinga n'alerte pas et ne se trade pas.
Il fait relire aussitôt les fils officiels, et `catalyst speed` mesure son avance sur eux.

**Ce qui limite la vitesse.** Mesuré le 1er janvier 2027 : le code prend quelques millisecondes par nouvelle, Yahoo environ 0,5 s et l'IA
plusieurs secondes (à mesurer sur ton PC). Changer de langage ne ferait donc rien gagner de visible. Le plus gros retard vient des flux
gratuits, servis depuis un cache d'une minute ou plus : seul un flux de nouvelles en direct peut le réduire.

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
| **Claude Code** | aucune : `claude` installé sur ce PC et connecté | non | passe par le forfait Claude ; compte dans ses limites d'utilisation |
| **Gemini** | `GEMINI_API_KEY` ([AI Studio](https://aistudio.google.com/api-keys)) | non sur le plan gratuit (`gemini.google_search: true` avec la facturation) | plan gratuit : limites par minute **et** par jour, par modèle |
| **Claude** | `ANTHROPIC_API_KEY` | oui | secours ou principal |

**Claude Code sans clé API.** Installer [Claude Code](https://code.claude.com/docs/en/setup), lancer `claude` une fois pour se
connecter avec le compte du forfait, puis `catalyst ai-check`. Le bot lance alors `claude -p` tout seul, un appel à la fois (deux de plus au maximum pour la voie rapide) :
- une `ANTHROPIC_API_KEY` du `.env` n'est jamais transmise à Claude Code (elle passerait avant le forfait et serait facturée) ;
- Claude n'a aucun outil : il lit le texte envoyé et répond, sans accès aux fichiers, aux commandes ni au web ;
- limite du forfait atteinte ou connexion expirée : Gemini, puis l'API Claude si leurs clés existent, prennent le relais et le bot
  réessaie Claude Code une heure plus tard. Retirer `anthropic` de `analyst.providers` exclut tout appel payant.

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
.venv/bin/catalyst audit --since 2026-11-22 --out data/audit.md
```

Ce que les cours ont fait après les nouvelles ÉCARTÉES (filtrées par mots-clés, rejetées, notées C) : le suivi
automatique ne mesure que les nouvelles notées, l'audit mesure aussi le reste avec les barres journalières Yahoo, par
type de nouvelle. Une famille qui monte souvent alors qu'on l'écarte à chaque fois = trou à corriger ; une famille où
les hausses sont rares et compensées par les baisses = rejet justifié. À relancer chaque semaine.

Chaque jour de semaine à 16 h 15 HE, `run` envoie la liste « À analyser » et l'état du bot. Avec `quality.enabled: false`, il envoie plutôt un **bilan** détaillé : nouvelles lues, niveaux, profils,
alertes, ce qui a empêché le niveau B, la plage horaire réellement couverte, les **pauses** du bot (veille du PC), les
**flux saturés** (communiqués perdus entre deux lectures), les **jours fériés / séances écourtées** (US ≠ Canada) et le
résultat du **scanner** (fortes hausses avec et sans nouvelle). Pas de bilan un jour de semaine = le bot ne tournait pas
(`notifier.daily_digest` dans `config/settings.yaml`).

### Scanner de marché

Une nouvelle seule ne dit pas si le marché s'en soucie ; un mouvement seul ne dit pas pourquoi. Toutes les 5 minutes en
séance (après les 15 premières minutes), le bot lit les plus fortes hausses du jour (screener Yahoo, US et Canada) et
cherche la nouvelle qui les explique dans **tout** ce qu'il a lu depuis la veille au soir, y compris les nouvelles écartées
par le filtre de mots-clés (résultats trimestriels, rachats d'actions…). Pour un titre américain sans communiqué dans nos
fils, il cherche un **8-K** à la SEC (Business Wire et ACCESS Newswire ne sont pas lus : leurs flux publics sont vides ou
bloqués). Base documentée : après une nouvelle publique, les mouvements tendent à se prolonger, sans nouvelle ils se
retournent plus souvent (Chan 2003) ; après un saut de cours, le titre continue en moyenne 1 à 3 mois (Jiang et Zhu 2017),
surtout sur les petites capitalisations. Tendance, pas certitude : niveau B. Réglages : `scanner` dans `settings.yaml`.

### Laisser tourner le bot

`run` empêche Windows de **mettre le PC en veille automatiquement** (`system.keep_awake`). Le 27/11/2026, le PC s'était
endormi de 13 h 49 à 19 h 13 : rien n'a été lu. Une veille demandée (capot fermé, bouton) reste possible : dans les options
d'alimentation, régler « Lorsque je ferme le capot » sur « Ne rien faire » si le portable reste fermé.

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
| `config/events.yaml` | événements à venir ajoutés à la main (facultatif) |
| `config/keywords.yaml` | mots-clés déclencheurs, signaux de dilution, bruit exclu (spam des cabinets d'avocats…) |
| `config/thresholds.yaml` | **tous** les seuils du moteur quant (rampes, fermeté, priced-in, RVOL, liquidité, niveaux) |
| `config/sector_margins.yaml` | marges supposées par secteur (hypothèse grossière, affichée dans l'alerte) |
| `config/settings.yaml` | extracteur (`rules` / `anthropic` / `ollama`), notification, délais de cotation, taux de change de repli |

Coûts : en mode `rules` (défaut), l'extraction est gratuite. L'analyste IA n'est appelé que pour les alertes A/B envoyées : gratuit sur le plan gratuit de Gemini (dans ses limites),
de l'ordre de quelques dizaines de centimes par alerte avec Claude Opus et recherche web. `anthropic` utilise `claude-haiku-5-5` (modèle léger,
de l'ordre de 0,0005 $ par communiqué filtré) ; `ollama` utilise un modèle local gratuit.

## Limites connues (à lire avant de faire confiance aux alertes)

- **Flux limités à leurs 20 derniers communiqués** (PR Newswire, GlobeNewswire, CNW) : aux heures de pointe (8 h, 9 h, 16 h),
  le flux général peut déborder entre deux lectures (24/11 : 8 h 02 et 9 h 02). Lecture toutes les 30 s, flux thématiques en
  filet, et saturation signalée dans le bilan. Pendant une pause du bot, tout ce qui dépasse les 20 derniers est perdu.
- **Business Wire et ACCESS Newswire** ne sont pas lus (flux publics vides, mal étiquetés ou bloqués, testés le 27/11/2026) :
  leurs sociétés américaines restent visibles via le scanner et EDGAR (8-K), avec un retard.
- **Halts canadiens** : avis « Canadian Investment Regulatory Organization Trading Halt - XXX » du fil CNW (format vérifié sur
  13 avis réels du 23 au 27/11/2026 ; l'ancienne version, qui attendait « CIRO », n'en avait détecté aucun).
- **Jours fériés** : calendriers NYSE et TSX 2026-2027 codés en dur dans `timeutil.py`, à mettre à jour chaque année.
- **yfinance** : non officiel, cotations canadiennes probablement retardées (~15 min), barres 1 min limitées à ~7 jours, revenus parfois absents.
- **Golden set synthétique** : 11 communiqués fictifs à 100 % ; la précision réelle sera plus basse. Ajoute de vrais communiqués annotés (objectif ~50).
- **Extracteurs LLM** testés avec un client simulé uniquement ; à valider avec `eval-extract --llm`.
- SEDAR+ et EDGAR ne sont pas encore des sources de détection.

## Structure

```
config/                 seuils, sources, mots-clés, réglages
src/catalyst/
  ingest/               RSS, HTML → texte, mots-clés, déduplication, EDGAR (8-K)
  extract/              regex (deterministic), LLM (llm), validateur, évaluation du golden set
  market/               yfinance, fournisseur statique, taux de change, halts, scanner de marché
  events/               radar d'événements à venir (dates futures, rappels, agenda)
  quant/                ATR, RVOL, mesures pré-annonce, matérialité, priced-in, score A/B/C
  notify/               Discord (verdict + 4 feux, suivi, pré-alerte halt), prompt Grok, mise en forme française
  analyst/              workflow IA à 3 agents (filtre, chercheur, analyste) ; backends Claude Code, Gemini et Claude ; gateway (limites de débit, retries) ; dossier de données
  demo/                 trades démo sur compte fictif (agent, courtier Alpaca paper, rapport)
  outcomes/             suivi des résultats, rapport
  backtest/             rejeu des seuils
  pipeline.py, cli.py   orchestrateur et ligne de commande
tests/                  276 tests hors-ligne (+ fixtures/golden)
examples/               communiqué et données de marché fictifs pour la démo
```

```bash
.venv/bin/python -m pytest
```

**CI** (`.github/workflows/ci.yml`) : tests importants et `catalyst check-apis`, une seule fois à l'ouverture d'une PR. Les
commits ajoutés ensuite ne la relancent pas : onglet Actions › CI › « Run workflow » pour la relancer.
