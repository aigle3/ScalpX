# ScalpX — bot Telegram central

Un seul bot Telegram pilote tous les terminaux MT5 d'un VPS Ubuntu (un terminal portable par compte, sous Wine).
Le bot **ne se connecte jamais aux comptes** et les EA **ne parlent jamais à Telegram** :
tout passe par des fichiers dans `Common/Files` du préfixe Wine
(`/home/scalpx/.wine/drive_c/users/scalpx/AppData/Roaming/MetaQuotes/Terminal/Common/Files`).

```
Telegram ⇄ bot Python ⇄ fichiers Common\Files ⇄ EA (un par terminal)
              │
              ├─ crée / lance / arrête les terminaux ~/mt5/instances/<login>_<serveur>/ (copies de ~/mt5/BASE) par Wine
              └─ se met à jour depuis GitHub (dépôt public, branche stable, sans jeton)
```

| Fichier (Common\Files) | Sens | Rôle |
|---|---|---|
| `statut_<id>.json` | EA → bot | heartbeat toutes les 5 s (solde, état, cycle, version…) |
| `events_<id>.jsonl` | EA → bot | notifications et événements |
| `cmd_<id>_<n>.json` | bot → EA | une commande par fichier, exécutée dans l'ordre |
| `ack_<id>_<n>.json` | EA → bot | résultat de chaque commande |
| `etat_<id>.json` | EA | copie de secours de l'état et du cycle |

`<id>` = `login_serveur`, tout caractère hors `[0-9A-Za-z]` remplacé par `_`.

## Installation

Voir `linux/LISEZMOI.md` : `sudo bash linux/install.sh` installe tout (Wine, Xvfb, Python, MT5 dans BASE, EA, bot,
services systemd `scalpx-xvfb` et `scalpx-bot`, droits administrateur limités) et ne demande que le token Telegram et le
chat_id. Les jetons GitHub et healthchecks.io se donnent ensuite dans Telegram (🛠 Système → 🔑 Clés et jetons).

- `.env` : `TELEGRAM_TOKEN`, `ALLOWED_CHAT_IDS`, `BACKUP_TOKEN`, `BACKUP_REPO`, `BACKUP_KEY` (clé de chiffrement dérivée du mot de passe), `HEALTHCHECK_URL` (jamais recopiés par les mises à jour).
- `config.toml` : chemins, `[wine]` (préfixe, écran `:99`, WebView2), symbole/période, délais, `[update]`. Toute option a une valeur par défaut.
- Production : service systemd `scalpx-bot` (`Restart=always`, `KillMode=process` : un redémarrage du bot ne ferme pas
  les terminaux). Contrôle : `.venv/bin/python main.py --check`. Journaux : `data/logs/bot.log`, `compile.log`, `crash.log`
  et `journalctl -u scalpx-bot`.

## Utilisation (tout par boutons, aucune commande « / »)

- **Accueil** (un message édité en place ; **📊 Tableau de bord** ou tout message le ramène en bas). Mis à jour toutes
  les 10 s tant qu'il est le dernier message ; recouvert par d'autres messages, il est republié en bas, en silence, après 5 min. **En tout premier,
  l'état du trading** (lu sur le robot le plus récent : tous ont les mêmes réglages) : 🟢 trading autorisé / ⛔ entrées
  bloquées (raison) / ⏸ pause (jusqu'à…) / ⚪ sans objectif / 🏖 vacances, l'objectif en cours (gain visé, cible,
  progression) ou le prochain créneau, les positions en cours, le **filtre News**
  (actif, désactivé ou news en cours), chaque filtre 🟢/🔴 avec la raison d'un blocage, et les 3 prochaines news.
  Puis l'état de l'ensemble (comptes 🟢/🟠/🔴, solde, jour, à retirer, alertes, VPS, versions, 🔔 mise à jour), une ligne
  par compte, et 4 menus : **👥 Comptes**, **⚡ Actions**, **📈 Rapports**, **🛠 Système**.
- **🧭 Filtres et positions** (accueil) : état des filtres (lu sur un robot : tous ont les mêmes réglages), signal
  bloqué ou non, et positions / ordres / flottant de chaque compte avec le total ; 📋 détail des positions en un message.
- **👥 Comptes** : liste détaillée, un bouton par compte, 🔎 filtre et ↕ tri (un bouton chacun, qui fait défiler les choix).
- **⏸ Pause** (fiche ou ⚡ Actions pour tous) : tout de suite jusqu'à ▶ Reprise, ou **programmée** 1 h / 2 h / 4 h /
  jusqu'à 08:00 : l'EA reprend tout seul à l'heure prévue (commande `PAUSE 2h`, `PAUSE 08:00`).
- **Fiche compte** : ⏸ Pause, ▶️ Reprise, **🎯 Objectif**, **⚙️ Paramètres** (74 réglages par boutons), **🧰 Commandes EA**
  (consultations, vacances, presets, valider, annuler l'objectif, 🛑 tout fermer), **🖥 Terminal** (redémarrer, lancer,
  arrêter, reconnecter, mettre à jour l'EA, supprimer), 📈 graphique.
- **⚡ Actions — tous les comptes lancés à la fois** : ⏸ pause (immédiate ou programmée), ▶ tout reprendre, **🎯 Objectif (tous)**,
  **⚙️ Paramètres (tous)** (lecture sur le 1er compte, réglage envoyé à chacun), **🧰 Commandes (tous)**, **🖥 Terminaux (tous)** (redémarrer, lancer, arrêter, réduire les fenêtres),
  🚀 déployer l'EA, ➕ nouveau compte, 🔕 mode silencieux. Toujours avec confirmation et un résumé par compte.
- **🕐 Créneaux d'objectif automatique** (⚙️ Paramètres → 🏆 Objectifs → 🕐 Créneaux, sur un compte, tous les comptes ou un preset) : liste des créneaux (✖ pour retirer), ➕ Ajouter = heure (0 à 23) puis minutes (00, 15, 30, 45), 12 au maximum ; activation, gain en % et fenêtre de lancement (5 / 10 / 15 min) ; seuils d'arrêt et de reprise dans 🏆 Objectifs ;
- **🎯 Objectif immédiat** (hors créneaux horaires) : +0,5 / 1 / 2 / 3 / 5 / 10 %, ou ✏️ 10 (€), +3%, =1250 (solde cible) ;
  le bot envoie `OBJECTIF` puis `DEMARRER` : la série démarre tout de suite et s'arrête à l'objectif.
- **💾 Presets** (⚡ Actions, ou 🧰 Commandes EA) : gardés par le bot (`data/presets.json`), communs à tous les robots.
  📸 créer depuis les réglages d'un robot (le premier preset se fait ainsi, depuis Telegram) ; 🔍 comparer avec les robots
  (réglage par réglage : valeur du robot → valeur du preset, avant d'appliquer) ; ⚙️ modifier réglage par
  réglage ; 📤 appliquer à tous les robots lancés, tout de suite (seules les différences sont envoyées, puis chaque robot
  est relu) : il devient le preset ⭐ actif. Toute modification du preset actif part aussitôt vers tous les robots ; un
  contrôle toutes les 5 min affiche 🟠 sur l'accueil les robots dont les réglages s'en écartent.
  Le preset actif est aussi écrit dans le `.set` de BASE (y compris après une mise à jour de l'EA) : un nouveau compte
  part de ces valeurs, puis le preset lui est appliqué juste après sa création (réglages sans input compris : fuseau,
  alertes, délais des news) ; le message « ✅ Compte créé » le confirme.
- **Capital insuffisant** : solde sous le seuil de reprise du preset (ex. 200) → alerte sonore (une fois, puis une autre
  quand le solde remonte) ; tout fermé → terminal garé 🟧 (revérifié toutes les 30 min). Seuil d'arrêt atteint (ex. 1000)
  → terminal garé 🅿️ jusqu'au retrait (vérifié toutes les 20 min). Dépôts et retraits : notifiés avec son.
- **📈 Rapports** : rapport des 24 h (aussi chaque soir), courbe des soldes (48 h à 90 j), **📄 rapport PDF** consolidé de tous les comptes (synthèse, performance, risques : comptes vidés, transferts
  internes, concentration ; comptes, fiches, réglages et mouvements) ; 👛 ta poche et le wallet : dépôts par carte,
  retraits vers ta banque et solde du wallet saisis dans Telegram (capital total, gain réel depuis le début,
  rapprochement du wallet, estimé depuis le dernier solde saisi) ; 🪙 comptes cent (montants ÷ 100 dans le rapport : auto selon la devise, oui ou non)
  (7 j, 30 j, 90 j, 6 mois, 1 an, ce mois-ci, cette année, tout, ou une date JJ/MM/AAAA ; jusqu'à 1000 jours), export CSV,
  statistiques par créneau, 🧪 backtest MT5, **🤖 optimiseur automatique**.
- **Historique des soldes** : 1 point par minute et par compte pendant 120 jours, puis 1 point par quart d'heure jusqu'à
  1000 jours (réduit chaque nuit à 04:00). Les seuils minimum / maximum et le preset ⭐ en vigueur sont notés à chaque
  changement (rapport PDF).
- **🧪 Backtest MT5** (📈 Rapports → 🧪, bot 4.13.0, EA 8.1.0) : lance le testeur MT5 du terminal de test (ticks réels) avec un preset (⭐ actif par défaut, ⚙️ ▸ pour changer), une date de début (1 j à 12 mois ou 📅 date JJ/MM/AAAA) et un minimum / maximum saisis pour ce test (↺ pour revenir à ceux du preset). Départ au minimum ; maximum atteint → retrait jusqu'au minimum (cycle gagné) ; solde sous le minimum → recharge au minimum (cycle perdu), le test continue. Labo coupé (plus rapide). Message de suivi en direct (⏹ arrêter), puis résultat (cycles et durées, gain net, drawdown, objectifs, trades longs / courts, gagnants / perdants, facteur de profit), graphique (solde, ▲ / ▼ cycles, gain net cumulé) et rapport HTML du testeur MT5 ; 🗂 derniers backtests. Un seul test à la fois (l'optimiseur attend).
- **🤖 Optimiseur automatique** (📈 Rapports → 🤖, bot 3.0.0, EA 7.7.0) : seul usage du testeur MT5 (plus de labo ni de backtest manuel dans Telegram). Chaque nuit à **21:00** par défaut, sans limite de durée, un backtest de 60 jours joue en parallèle les réglages actuels et jusqu'à 38 variantes d'**une catégorie**, 4 nuits à la suite : 🧱 Grille et lots (ATR grille, grille min/max, ordres en attente, multiplicateur de lot, trades avant multiplication) → 📐 Signal et TP (EMA rapide/lente, période ATR, multiplicateur ATR du TP, TP min/max) → 🛡️ Filtres (on/off, ATR min/max, volume min/max, extension max, corps de bougie, bougies du signal récent) → 🎯 Objectif et créneaux. Choix sur 30 jours, sécurité sur 60 jours (jamais de compte perdu, drawdown < 90 %) ; variantes à ±1 cran, seules ou combinées deux à deux dans une même famille ; à résultat presque égal, la valeur entourée de bons résultats est préférée (plateau). Variantes qui changent le signal ou un seuil de filtre : recalculées entièrement et comparées à un témoin calculé de la même façon. Créneaux : retrait au-delà de 80 % de drawdown sur 60 j, ajout d'une heure pile libre testée seule si elle reste sous 80 %, ne perd jamais le compte et gagne ; jamais le dernier créneau ; coupures jamais touchées. Après 3 passages sans changement, un réglage est cherché 2 puis 4 crans plus loin, puis revient à 1 cran. Nuit 🛟 Sécurité inchangée. Message avec ancienne / nouvelle valeur, raison et ↩️ Annuler ; 📜 journal (`data/logs/optim.log`) ; ❓ guide ; 🔑 terminal de test (compte du broker, démo ou réel, configuré une fois : login, serveur, mot de passe effacé aussitôt) ; ⏹ arrêter le test en cours.
- **📝 Rapport quotidien** (22 h, du lundi au vendredi ; bouton 📝 à tout moment) : capital global et évolution sur 24 h (hors dépôts et retraits), objectifs atteints / manqués, une ligne par compte, alertes seulement s'il y en a.
- **🛠 Système** : versions bot/EA, VPS, BASE, GitHub (et expiration du jeton), surveillance externe, dernière sauvegarde,
  ⬆ mises à jour, 🔨 compiler l'EA, 📜 journaux, 🔄 redémarrer le bot, ⏪ revenir à la version précédente.
- **Surveillance externe** : `HEALTHCHECK_URL` (🔑 Clés et jetons, ex. healthchecks.io) reçoit un ping par minute ; s'il cesse, le service prévient.
- **Sauvegarde** de l'historique (`scalpx.db`) chaque nuit dans `data/backups` (14 conservées) et ☁️ sauvegarde complète (base + presets), chiffrée, dans un dépôt privé de l'utilisateur créé par le bot.
- **Watchdog** : relance les terminaux DEMARRE disparus (3 fois par heure max, puis alerte) ; un arrêt volontaire n'est jamais relancé.
  Terminal vivant mais **EA muet** (plus de heartbeat) depuis `muet_restart_s` (300 s par défaut, 0 = jamais) : arrêt forcé puis relance, avec la même limite de 3 relances par heure (puis alerte « je n'insiste plus »). Les positions restent chez le broker et l'EA reprend dès son retour.
- **🧾 Journal des actions** (🛠 Système) : tout ce qui est demandé depuis Telegram et change quelque chose (réglages, pause, objectif, fermeture, lancer/arrêter/redémarrer/supprimer un terminal) avec l'heure, le compte et le résultat ; la même action sur plusieurs comptes tient sur une ligne ; 30 jours conservés. Les simples consultations n'y figurent pas.

## Mises à jour

1. Chaque commit sur `main` est testé par GitHub ; s'il passe, la branche `stable` avance. Le bot télécharge `stable`
   (toutes les minutes) dans `~/scalpx/release`.
   Une publication n'est proposée qu'après 2 min sans autre publication ; s'il y en a plusieurs, elles sont proposées
   une par une, dans l'ordre (la suivante après l'installation de la précédente).
2. Telegram : « ⬆ Mise à jour disponible » avec la description et les versions (ex. Bot 1.2.0 → 1.3.0, EA 5.3.0 → 5.3.1).
3. **Installer** : fichiers du bot copiés puis redémarrage du bot (les terminaux continuent) ; sources de l'EA et `.set` copiés
   dans BASE, `version.txt` écrit en dernier → compilation automatique (MetaEditor de BASE) → proposition de déploiement.

Versions à trois niveaux, indépendantes : bot (`version.txt` du bot) et EA (`ea/version.txt`, `SX_VERSION`).

## Déploiement de l'EA sur les comptes

Tout nouvel `.ex5` dans BASE (compilation automatique, bouton 🔨 ou F7 dans MetaEditor) est proposé : tous, un compte
d'abord, une sélection ou plus tard. Compte par compte, **tout de suite** (positions et ordres laissés chez le broker avec leur TP, repris par le nouvel EA ; `deploy_wait_flat = true` dans `[timing]` pour attendre d'abord la fin de la série, comme avant) → sauvegarde de l'ancien `.ex5`
(`ex5_backup/`) → arrêt propre → copie du seul `.ex5` → relance → vérification d'un heartbeat frais, état et cycle inchangés.
Échec : ancien `.ex5` restauré, déploiement stoppé. Un déploiement interrompu (redémarrage du VPS) se reprend ou s'annule.

Changer à la main `BASE/version.txt` déclenche aussi une compilation (version écrite dans les sources), sauf si les sources
sont plus récentes.

## Écran virtuel et WebView2

Les terminaux s'affichent sur l'écran virtuel Xvfb `:99` (service `scalpx-xvfb`) : aucune fenêtre à ranger. Les pages web
intégrées de MT5 (WebView2 / Edge, ≈ 300 Mo par terminal) sont coupées par défaut ; 🖥 Serveur → 🧩 les réactive.

## Profil MT5

Avant chaque lancement, le bot vide le profil `Default` du terminal de l'instance (jamais BASE) : un seul graphique
(symbole + EA) s'ouvre. Les lancements utilisent `scalpx_run.ini` (Login + Server, sans mot de passe).

## Dépannage

| Symptôme | Piste |
|---|---|
| BASE non conforme | `.ex5`, `.set` ou `terminal64.exe` manquant, ou un graphique de BASE porte l'EA |
| Création : « aucun heartbeat » | EA absent de BASE, AutoTrading désactivé, antivirus ; voir 📜 Journal du bot |
| Création : « compte non connecté » | mot de passe ou nom de serveur différent de celui de MT5 |
| 🟠 « EA en double » | un graphique de plus porte l'EA dans l'instance |
| Bot : « Conflit 409 » | un autre bot utilise le même token |
| Mot de passe changé chez le broker | fiche compte → **🔑 Reconnecter** |

## Développement

```bat
.venv\Scripts\python -m pytest -q
```

Un faux EA et de faux terminaux simulent les fichiers ; aucun vrai MT5 ni Telegram n'est nécessaire (stub `tests/stubs/telegram`).
