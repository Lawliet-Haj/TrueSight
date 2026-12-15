# Pointeuses ZKTeco lues par TrueSight — conception

- Date : 01/12/2026
- Statut : à valider par Haja (approche 1 retenue le 01/12/2026 ; lecteur = pyzk dans un programme
  à part, choix du 01/12/2026)
- Dépôts touchés : **TrueSight** (serveur + agent). **Odoo : aucun changement de code.**

## 1. Pourquoi

Les pointeuses biométriques ZKTeco des sites hors de France doivent remonter leurs pointages dans
Odoo (module `mcm_pointage_zkteco`, sur stage et staging, pas en prod). Odoo ne peut pas joindre une
pointeuse : elle est sur le réseau local du site. Aujourd'hui, un **relais** Python
(`MCM/addons_project/mcm_pointage_zkteco/relais/relais_pointeuse.py`) doit tourner en permanence sur
une machine du site. À Tana, il n'est toujours lancé qu'à la main, trois semaines après l'essai.

TrueSight a déjà, sur chaque site, des PC allumés, supervisés, mis à jour seuls et joignables depuis le
serveur. Haja (01/12/2026) : on fait faire le relais par TrueSight, et **si un PC n'est pas disponible,
on passe au suivant, et ainsi de suite**.

Premier site : **Sahloul (Tunisie)**, deux pointeuses `10.216.1.21` et `10.216.1.49`.

## 2. Objectifs, non-objectifs, anti-objectifs

**Objectifs**
- Les pointages des pointeuses d'un site arrivent dans Odoo toutes les 5 minutes environ, sans
  installation propre au pointage sur les PC.
- Aucun PC n'est indispensable : si celui qui s'en charge est éteint, hors réseau ou en panne, un autre
  PC du même réseau prend la suite, automatiquement.
- On voit dans TrueSight, par pointeuse : dernière synchro réussie, PC qui l'a faite, écart d'horloge,
  erreurs ; une alerte part quand un PC essaie et échoue durablement, jamais parce qu'aucun PC n'est
  allumé (la pointeuse garde tout).

**Non-objectifs**
- Aucun changement dans Odoo : l'API `/pointage/pointeuse/api/v1` (`hello`, `sync`), les jetons par
  pointeuse et toute la logique (doublons, heure fausse, anomalies, liaison des personnes) restent tels
  quels.
- Pas de protocole « push » (ADMS) : les pointeuses de Sahloul et de Tana répondent sur le port TCP 4370.
- Pas d'UDP : seul le TCP 4370 est à prendre en charge.
- Pas d'écriture sur la pointeuse autre que la remise à l'heure, désactivée par défaut. Ni effacement,
  ni ajout de personnes, ni Comm Key posée par TrueSight.
- Pas de remplacement immédiat du relais de Tana : il suivra une fois Sahloul en place (§ 10).

**Anti-objectifs (échec même si « ça marche »)**
- Des pointages des salariés stockés dans TrueSight. TrueSight ne garde que des comptes rendus
  (nombres, heures, messages d'erreur), jamais de pointage ni de nom.
- Deux PC qui lisent la même pointeuse en même temps (une ZKTeco gère mal deux connexions).
- Un jeton Odoo visible : dans un journal, une réponse d'API autre que la tâche confiée au PC choisi,
  le journal d'audit ou un fichier sur un PC.
- Un PC qui « tient » une pointeuse sans rien faire et empêche les autres de prendre la suite.

## 3. Ce qui existe

**Odoo (`mcm_pointage_zkteco` 19.0.1.3.0)**
- `GET /pointage/pointeuse/api/v1/hello` (Bearer = jeton de la pointeuse) → `serial`, `device_tz`,
  `import_from` (date de reprise), `target_device_time` (heure juste dans le fuseau de l'horloge de la
  pointeuse), `last_seq` (dernier n° de pointage reçu), `last_record_count`.
- `POST …/sync` → corps `{serial, device_time, punches[], last_seq, record_count, users?}` ; chaque
  pointage `{seq, user_id, time, verify, state, after?, before?}`. 500 pointages au plus par envoi.
  Odoo ignore ce qu'il a déjà reçu. Il retient le n° de série au premier envoi et refuse ensuite une
  autre pointeuse (`wrong_device`). Réponse 200 `{ok, created, already, done, anomalies, bad_clock,
  duplicates, unknown_numbers}` ou 409 `{ok: false, error, message}` ; 401 si jeton inconnu.
- Le jeton n'est gardé dans Odoo que sous forme d'empreinte : Odoo ne peut pas le redonner.
- Le relais actuel contient la logique d'envoi à reprendre (§ 6.2) : départ à la date de reprise à la
  première synchro, reprise au `last_seq` d'Odoo ensuite, retour à 0 si la pointeuse garde moins de
  pointages qu'avant, heure fausse signalée avec l'heure du pointage juste d'avant (`after`) et
  d'après (`before`), envoi par lots de 500, liste des personnes dans le dernier lot.

**TrueSight (agent 1.5.14, serveur Flask + PostgreSQL)**
- L'agent est un service SYSTEM. Il envoie un battement (`heartbeat`) toutes les 30 s ; la réponse
  porte déjà des consignes (`config`, `remote_session`, `agent_update`).
- Les postes sont rangés par emplacement (`sites`). « Tunisie » regroupe **deux bureaux** (deux IP
  publiques). TrueSight ne connaît pas l'IP locale des postes.
- Une boucle de fond tourne toutes les 60 s (alertes, commandes perdues) ; les alertes partent vers n8n.
- Le réveil à distance (`wol.py`) passe déjà par un poste en ligne du même emplacement : même idée.
- Le serveur tourne avec 1 worker gunicorn et 256 threads.

**Test du 01/12/2026** (lot TrueSight `818f25a3`, lecture seule) : 16 postes « Tunisie » sont sur
`10.216.1.0/24` (passerelle `.254`) et joignent les deux pointeuses (TCP 4370 + ping) ; les 13 autres
sont sur `192.168.1.0/24`, sans accès. Adresses physiques des pointeuses en `00-17-61-…`, même préfixe
que la ZKTeco X628-C de Tana. Modèle, firmware et Comm Key de Sahloul : inconnus.

## 4. Approches envisagées

1. **Le PC choisi envoie lui-même à Odoo (retenue par Haja le 01/12/2026).** TrueSight choisit un PC du
   réseau de la pointeuse et lui confie la tâche avec le jeton Odoo ; le PC lit la pointeuse et appelle
   l'API Odoo directement ; TrueSight ne reçoit qu'un compte rendu. Rien ne change dans Odoo, aucun
   pointage ne passe par TrueSight. En contrepartie, TrueSight garde les jetons Odoo et les remet au PC
   choisi.
2. **Les pointages passent par le serveur TrueSight**, qui les transmet à Odoo. Le jeton ne quitte pas
   le serveur, mais les pointages des salariés transitent et attendent sur le serveur TrueSight (un lieu
   de traitement de plus, alors que la sortie des données de Tunisie est déjà le point sensible). Il
   faut aussi une file d'attente avec nouveaux essais côté serveur, et c'est une panne possible de plus.
3. **Commandes TrueSight sans toucher à l'agent** : le relais actuel emballé en `.exe` sur les 16 PC, et
   une commande « synchronise » envoyée toutes les 5 minutes. Pas de nouvelle version d'agent, mais
   environ 300 commandes par jour et par pointeuse dans le journal, le jeton dans le texte des
   commandes et un `.exe` à tenir à jour à la main.

## 5. Vue d'ensemble

```
Pointeuse ──TCP 4370, réseau local──> PC choisi (agent TrueSight 1.6.0) ──HTTPS──> Odoo (API hello/sync)
                                          ▲  │
         battement : « tâche : pointeuse 1 »  │  compte rendu : réussi / erreur, nombres, écart d'horloge
                                          │  ▼
                                    Serveur TrueSight
                     (pointeuses, choix du PC, bascule, écran, alertes)
```

## 6. Conception

### 6.1 Serveur TrueSight

**Données**
- `pointeuses` : nom, emplacement (`site_id`, obligatoire), IP, port (4370), Comm Key (facultative,
  chiffrée), adresse Odoo (`https://…`, celle du staging d'abord), jeton Odoo (chiffré, saisi une fois,
  jamais réaffiché) ; **adresse et jeton sont facultatifs à la création** : sans l'un des deux, la
  pointeuse ne synchronise jamais mais peut être testée (R8) ; intervalle (5 min), remise à l'heure (non par défaut) et son seuil (60 s), seuil
  d'alerte (1 h d'échecs de suite), active (oui/non ; **décochée par défaut** à la création, R8), état courant (§ 6.3), titulaire (dernier PC
  ayant réussi), PC en charge + fin de la réservation (`lease_until`), prochaine synchro due,
  dernière synchro réussie, dernier écart d'horloge, dernier nombre de pointages gardés par la pointeuse,
  capacité de sa mémoire, empreinte des 10 premiers pointages (§ 6.2), n° de série, nom et firmware
  lus, depuis quand la pointeuse attend un PC, depuis quand toutes les tentatives échouent (§ 6.3).
- `pointeuse_pc` (une ligne par pointeuse et PC) : dernière réussite, dernier échec et sa nature,
  échecs d'affilée, pause jusqu'à (`pause_until`).
- `pointeuse_tentatives` : une ligne par tâche confiée (heure, PC, nature : synchro ou test, résultat,
  nombres envoyés / créés / déjà reçus / anomalies, écart d'horloge, durée, message). Gardée 30 jours.
  Aucun pointage, aucun nom.
- `agents.local_ipv4` (nouvelle colonne, JSON) : adresses IPv4 locales du poste (`"10.216.1.129/24"`),
  envoyées par l'agent 1.6.0 ; affichées aussi sur la fiche du poste (utile en soi).
- Schéma ajouté par `migrations.ensure_schema()` comme les colonnes précédentes.

**Secrets.** Jeton Odoo et Comm Key chiffrés en base (Fernet, bibliothèque `cryptography`) avec une clé
`POINTEUSES_KEY` du `.env` ; sans cette clé, le serveur refuse d'enregistrer une pointeuse. Un vidage
de la base seul ne révèle donc rien. Le serveur TrueSight n'est pas Odoo.sh : la règle « ne pas
toucher à `cryptography` » du dépôt Odoo ne le concerne pas. Les jetons n'apparaissent dans aucune
réponse d'API sauf la tâche remise au PC choisi, ni dans le journal d'audit (qui note « jeton changé »).

**Droits.** Les administrateurs voient les pointeuses ; seul un superadmin crée, modifie, supprime ou
change un jeton. Chaque création, modification et action est auditée.

**Interrupteur général** `POINTEUSES_ENABLED` (vrai par défaut) : faux = aucune tâche n'est confiée.

### 6.2 Agent TrueSight 1.6.0

**Lecteur de pointeuse : pyzk dans un programme à part (choix de Haja, 01/12/2026).**
- Un petit programme **`truesight-pointeuse.exe`**, livré dans le paquet de l'agent (dossier à part,
  construit par `build.ps1` avec son propre point d'entrée PyInstaller), utilise **pyzk 0.9** (version
  figée ; c'est elle qui a lu sans erreur les 70 000 pointages de la X628-C de Tana).
- L'agent le lance pour chaque tâche (processus enfant, délai borné par la fin de la réservation) :
  - **entrée** (JSON sur l'entrée standard) : IP, port, Comm Key, délai, mode (`lecture` ou
    `identification`), heure juste de la pointeuse donnée par Odoo, remise à l'heure demandée ou non
    et son seuil ;
  - **sortie** (JSON sur la sortie standard) : réussite ou nature d'erreur (`pointeuse_injoignable`,
    `pointeuse_refuse`, `pointeuse_erreur`), n° de série, nom, firmware, plateforme, heure de la
    pointeuse, écart d'horloge, remise à l'heure faite ou non, personnes (numéro + nom) et pointages
    (numéro, heure, mode de vérification, choix Entrée/Sortie), dans l'ordre de la pointeuse. En mode
    `identification`, seulement les nombres (personnes, pointages), jamais de nom ni de pointage. Dans
    les deux modes, la capacité de la mémoire de la pointeuse (pointages qu'elle peut garder).
  - L'heure est lue en dernier et l'écart calculé par le programme, qui avance l'heure juste du temps
    écoulé depuis son lancement (même règle que le relais).
- **Ce programme ne voit jamais le jeton Odoo** : c'est l'agent qui parle à Odoo.
- Le programme est sous **GPL-2.0** (il importe pyzk) ; son code source et celui de pyzk 0.9 sont
  livrés avec lui dans le paquet (`truesight-pointeuse-source.zip`). L'agent reste un programme
  distinct qui le lance et lit sa sortie : lecture usuelle de la GPL pour deux programmes séparés qui
  échangent par la ligne de commande. À faire confirmer, ce n'est pas un avis juridique.
- Approche écartée : un lecteur écrit par nous dans l'agent. Aucune question de licence, mais c'est la
  plus grosse part du travail (session, Comm Key, lecture en blocs, plusieurs formats
  d'enregistrement) et un format inattendu à Sahloul aurait coûté une nouvelle version de l'agent.

**Exécution d'une tâche** (fil dédié, une tâche à la fois, l'une après l'autre) : la logique du relais
actuel, **sans tampon local** (la pointeuse garde tout en mémoire, Odoo retient `last_seq` : rien ne
se perd si une synchro saute).
1. `hello` à Odoo (heure juste, `last_seq`, date de reprise). Odoo injoignable → compte rendu
   `odoo_injoignable`, fin.
2. Lecture de la pointeuse (l'heure en dernier). Remise à l'heure seulement si la tâche le demande et
   que l'écart dépasse le seuil. **L'heure est relue après la remise (R13), sur une NOUVELLE
   connexion** : elle n'est dite faite (`clock_set`) que si l'écart restant est d'au plus 5 s. Sinon
   le programme rend `clock_set_ignored`, la synchro reste réussie et son compte rendu porte le
   message « Remise à l'heure sans effet… ». Si la reconnexion échoue, la lecture reste bonne et la
   remise n'est dite ni faite ni ignorée (la lecture suivante mesure l'écart). Vécu : le 11/12/2026,
   relue dans la même connexion, la X628-C de Tana semblait ignorer la commande ; l'essai du
   15/12/2026 a montré qu'elle l'applique mais ne montre la nouvelle heure qu'à la connexion
   suivante (avance de 2 min lue sur la connexion d'après, puis remise par TrueSight). Agent 1.6.1.
3. Préparation et envoi par lots de 500 comme le relais (`preparer`, `premier_a_envoyer`, retour à 0
   si la pointeuse garde moins de pointages que `last_seq`), personnes dans le dernier lot.
   **Mémoire effacée ou réécrite** (choix de Claude) : reprendre au `last_seq` suppose que la liste de la
   pointeuse n'a fait que s'allonger. Si elle a été vidée puis s'est remplie au-delà de l'ancien
   `last_seq` entre deux lectures (PC tous éteints une semaine, logiciel qui vide la pointeuse, mémoire
   pleine qui écrase les plus anciens), on sauterait des pointages sans le voir. L'agent calcule donc
   une **empreinte** (SHA-256) des 10 premiers pointages de la pointeuse (numéro, heure, choix) et la
   rend au serveur ; le serveur la redonne avec la tâche suivante. Empreinte différente, ou moins de
   pointages qu'à la dernière réussite → l'agent renvoie tout depuis la date de reprise (Odoo écarte ce
   qu'il a déjà). L'empreinte ne permet pas de retrouver un pointage : elle porte sur dix à la fois.
4. Compte rendu au serveur TrueSight.

**Erreurs d'Odoo** (choix de Claude) : 401 (jeton inconnu), 404 (API absente : module non installé ou
base remplacée par une reconstruction du staging) et 409 `wrong_device` / `bad_request` / `too_many`
→ `odoo_refuse` (erreur de réglage) ; nom introuvable, délai dépassé, connexion refusée, 5xx →
`odoo_injoignable` (passager).

**Délais** : connexion à la pointeuse 10 s ; tâche abandonnée 30 s avant la fin de la réservation.

**Secrets côté PC** : le jeton et la Comm Key ne vivent qu'en mémoire le temps de la tâche, ne sont
jamais écrits sur disque ni journalisés. Appels Odoo en HTTPS avec vérification du certificat ; une
adresse Odoo qui n'est pas en `https://` est refusée.

**IP locales** : l'agent ajoute `local_ipv4` aux métadonnées du battement (à chaque changement, et au
moins une fois par heure).

### 6.3 Choix du PC et bascule (« on passe au suivant »)

**PC candidats pour une pointeuse** : agent actif, version ≥ 1.6.0, **même emplacement** que la
pointeuse, **en ligne** (battement depuis moins de 90 s), dont une IP locale est dans le **même
sous-réseau** que la pointeuse, et **pas en pause** pour cette pointeuse.

**Ordre** : le titulaire (dernier PC qui a réussi) d'abord ; puis les PC qui ont déjà réussi, du plus
récent au plus ancien ; puis les autres, par nom de poste. On garde ainsi le même PC tant qu'il
fonctionne, ce qui rend les journaux lisibles.

**Attribution, au battement** : quand un PC envoie son battement, le serveur regarde chaque pointeuse
active de son emplacement qui est due et sans réservation en cours. Si ce PC est le **premier
candidat** de l'ordre, il la réserve pour 4 minutes par un `UPDATE … WHERE lease_until IS NULL`
conditionnel, réussi seulement si une ligne a été modifiée (`rowcount == 1`) : deux battements
simultanés ne la confient donc pas deux fois. Pour une synchro, l'UPDATE vérifie aussi que l'adresse
Odoo et le jeton sont encore posés, et la tâche part dans
la réponse du battement (champ `pointeuse_jobs`). Sinon, rien : le premier candidat la prendra à son
propre battement, dans les 30 s.

**Fin de tâche** :

| Ce qui arrive | Effet sur le PC | Effet sur la pointeuse |
|---|---|---|
| Réussite | devient titulaire, échecs remis à 0 | prochaine synchro = maintenant + intervalle |
| `pointeuse_injoignable` (pas de connexion) | pause 15 min ; 3 échecs d'affilée sans jamais avoir réussi → pause 24 h (« hors réseau ») | due tout de suite : le candidat suivant la prend à son battement |
| `odoo_injoignable` | pause 5 min | due tout de suite (un autre PC essaie) |
| `pointeuse_erreur` (session coupée, réponse illisible, pointeuse occupée) | pause 5 min | due tout de suite |
| Pas de compte rendu à la fin de la réservation (PC figé, éteint en cours) | pause 15 min | la boucle de fond libère la réservation ; due tout de suite |
| `pointeuse_refuse` (Comm Key refusée) ou `odoo_refuse` (401, 404, `wrong_device`, `bad_request`, `too_many`) | aucun | **bloquée** : erreur de réglage, plus aucune tâche jusqu'à « Remettre en route », alerte immédiate |

**Pauses (R10).** Changer l'IP, le port ou la Comm Key d'une pointeuse, ou cliquer sur « Synchroniser
maintenant » ou « Remettre en route », lève les pauses de tous les PC pour cette pointeuse (la
situation qui les justifiait a peut-être changé). Un **test de lecture raté** ne met jamais le PC en
pause, ne compte pas dans les 24 h, ne bloque pas la pointeuse et n'alerte pas.

**Annonce d'une mise à jour (R12).** Les tâches sont remises même quand le battement annonce aussi
une mise à jour de l'agent : seul le premier candidat peut réserver, donc en retenir les tâches
bloquerait la pointeuse pour tous si ce PC n'arrive pas à se mettre à jour. Coût accepté : une tâche
parfois perdue pendant la bascule ; sa réservation expire (« sans compte rendu »), pause de 15 min,
et le PC suivant prend la main.

**Aucun candidat** (tous éteints, en pause ou hors réseau) : état « En attente d'un PC » ; la pointeuse
reste due et part dès qu'un candidat revient. Si **tous** les candidats échouent par
`pointeuse_injoignable`, c'est probablement la pointeuse elle-même (coupure) : état « En échec » (le
message le dit). Les pauses de 15 min font qu'on la réessaie régulièrement.

**Principe : le PC n'est qu'un transport** (précisé par Haja le 01/12/2026). La pointeuse garde tout
son historique ; tant qu'aucun PC n'est là, les pointages attendent dans la pointeuse et partent en
entier au retour du premier PC. Attendre n'est donc jamais une panne, et **on n'alerte jamais parce
que personne n'a essayé**, seulement quand un PC a essayé et a échoué.

**États** (page Pointeuses) : **À jour** (dernière réussite il y a moins de intervalle + 240 s + 60 s ;
R9) · **En retard** (la dernière réussite est plus ancienne ; jamais d'alerte, c'est un simple
constat, et « jamais synchronisée » quand aucune réussite n'existe) · **En attente d'un PC** (depuis …, sans alerte ; la page
précise si des PC de l'emplacement sont en ligne sans être sur le réseau de la pointeuse) ·
**En échec** · **Bloquée : réglage**.

**Alertes** (canal n8n existant ; chacune se clôt seule à la synchro réussie suivante) :
- **Bloquée : réglage** : immédiate.
- **En échec** : des PC ont réellement essayé et **toutes** leurs tentatives échouent depuis plus d'**1 h**
  (seuil réglable). Cas typiques : pointeuse débranchée ou en panne (les salariés ne peuvent plus
  pointer du tout : c'est la seule vraie perte possible, il faut que le site le sache), réseau du site,
  Odoo inaccessible.
- **Mémoire de la pointeuse à 90 %** : TrueSight n'efface jamais rien sur la pointeuse et sa mémoire
  se remplit (Tana : 70 525 sur 100 000). Pleine, une pointeuse cesse d'enregistrer ou écrase les plus
  anciens selon son réglage. Le programme de lecture rend la capacité de la pointeuse avec le nombre
  de pointages.

Limite acceptée : si le réseau du site change et qu'aucun PC n'est plus reconnu comme candidat, rien
n'alerte ; la page le montre (« En attente d'un PC depuis … », PC en ligne hors du réseau).

**Pointeuse occupée** : si un autre logiciel lit la pointeuse en même temps (logiciel ZKTeco sur un
poste, par exemple), la tâche échoue en `pointeuse_erreur` ; les pauses de 5 min et l'alerte « En
échec » couvrent le cas. TrueSight ne peut pas empêcher un autre logiciel de se connecter.

**Exemple** : à 18 h 00, le titulaire DESKTOP-27THG5O s'éteint. À la synchro due de 18 h 03, il n'est
plus en ligne : le candidat suivant, NF1K7BC-3, la prend à son battement (≤ 30 s). Si NF1K7BC-3 se
fige, sa réservation expire à 18 h 07 et le suivant prend la main. Retard au pire : intervalle + 4 min
par PC défaillant.

### 6.4 Échange serveur ↔ agent

- **Réponse du battement** : `pointeuse_jobs: [{job_id, kind: "sync"|"test", pointeuse_id, name, ip,
  port, comm_key, odoo_url, odoo_token, set_clock, clock_threshold_s, expires_in_s, deadline, previous_fingerprint,
  previous_record_count}]`. Absent quand il n'y a rien à faire. **`expires_in_s`** est la durée dont
  dispose la tâche : l'agent mesure sa limite avec son horloge monotone à partir de la réception, jamais
  avec l'heure du PC (R11) ; `deadline` n'est là qu'à titre d'information. Un agent < 1.6.0 n'en reçoit jamais.
- **Compte rendu** : `POST /api/v1/agents/<agent_id>/pointeuse-jobs/<job_id>` (authentification de
  l'agent) ; refusé si la tâche n'a pas été confiée à cet agent ou si elle est déjà close. Corps :
  `{ok, error_kind, message, serial, device_name, firmware, record_count, user_count, fingerprint,
  full_resend, sent, created, already, anomalies, bad_clock, clock_offset_s, clock_set, duration_s}`. Les numéros sans fiche que
  renvoie Odoo ne sont pas remontés : on les lit dans Odoo.
- **Test de lecture** (`kind: "test"`) : lit la pointeuse sans appeler Odoo et rend n° de série, nom,
  firmware, heure, nombre de personnes et de pointages. Il sert à vérifier une pointeuse avant de lui
  donner un jeton Odoo : il peut donc tourner avant la saisie du jeton et sur une pointeuse inactive
  (R8), et ses résultats (série, nom, firmware, nombres) s'affichent sur la page.

### 6.5 Écran TrueSight

Nouvelle page **Pointeuses** dans le rail :
- liste par emplacement : nom, IP, état (À jour / En retard / En attente d'un PC / En échec / Bloquée : réglage),
  dernière synchro réussie, PC qui l'a faite, écart d'horloge, pointages gardés et remplissage de la
  mémoire ;
- création : jeton et adresse Odoo facultatifs, « Active » décochée par défaut (R8) ;
- fiche : réglages (le jeton s'affiche « défini », avec « Changer le jeton »), PC candidats avec leur
  état (titulaire, en pause jusqu'à…, hors réseau), 50 dernières tentatives, boutons « Synchroniser
  maintenant », « Tester la lecture » et « Remettre en route ».

Le style suit le tableau de bord existant ; pas de maquette à valider.

### 6.6 Odoo

Rien à coder. Le staging est aujourd'hui celui d'**Odoo.sh**,
`https://mcm-call-support-stage-41290489.dev.odoo.com` : adresse publique en HTTPS, `mcm_pointage` et
`mcm_pointage_zkteco` y sont installés depuis le 11/11/2026. Une reconstruction (« Rebuild ») du staging
change son adresse et remplace sa base par une copie de la production, où le module n'est pas : la
pointeuse passe alors « Bloquée : réglage » (401 ou 404) avec une alerte, et il faut refaire les fiches
et les jetons, puis corriger l'adresse dans TrueSight. Même chose quand Odoo quittera Odoo.sh : on change
l'adresse Odoo de la pointeuse dans TrueSight.

Mise en place sur le **staging** (prod plus tard, sur GO) :
1. Pointage › Sites : site Tunisie **actif**, fuseau `Africa/Tunis`.
2. Deux fiches pointeuse (Sahloul 1 et 2) : fuseau de l'horloge de la pointeuse, date de reprise,
   « Nouveau jeton du relais » ; chaque jeton se colle dans la pointeuse correspondante de TrueSight.
3. Lier les numéros des personnes aux fiches employé, comme à Tana.

## 7. Tests

- **Serveur (pytest)** : ordre des candidats ; filtre emplacement + sous-réseau + version + en ligne ;
  réservation unique sous deux battements simultanés ; réservation expirée → candidat suivant ;
  chaque nature d'échec et sa pause ; blocage sur erreur de réglage puis « Remettre en route » ; aucun
  candidat (pas d'alerte, même longtemps) ; alerte après 1 h d'échecs réels puis clôture ; alerte
  mémoire à 90 % ; compte rendu refusé pour un autre agent ou une tâche close ;
  jeton absent de toute réponse sauf la tâche confiée, et chiffré en base ; audit.
- **Programme `truesight-pointeuse`** : sortie JSON produite à partir d'un faux objet pyzk (personnes,
  pointages, heure, remise à l'heure au-delà du seuil seulement, mode `identification` sans nom ni
  pointage) ; chaque nature d'erreur (connexion impossible, Comm Key refusée, session coupée).
- **Agent** : exécution d'une tâche contre un faux Odoo et un faux programme de lecture (première
  synchro depuis la date de reprise, reprise au `last_seq`, retour à 0, empreinte changée → renvoi
  complet, lots de 500, `after`/`before` sur heure fausse, Odoo injoignable, 409, 404, 401, programme
  qui dépasse son délai ou rend un JSON illisible) ; aucun jeton dans les journaux ni dans l'entrée du
  programme de lecture.
- **Sur une vraie pointeuse, en lecture seule** : la X628-C de Tana (`192.168.88.131`) est joignable
  depuis le PC de Haja. On y lance `truesight-pointeuse.exe` construit, en modes `identification`
  puis `lecture`, et on compare au relais actuel (mêmes personnes, mêmes pointages, même ordre).
- **Bout à bout sur le staging** : « Tester la lecture » sur les deux pointeuses de Sahloul, puis
  synchro ; on éteint (ou on sort du réseau) le titulaire et on vérifie la bascule.

## 8. Déploiement

1. Serveur TrueSight (sauvegarde d'abord, puis déploiement avec `docker-compose.standalone.yml`) :
   tables et colonne ajoutées seules ; sans pointeuse enregistrée, rien ne change pour le parc.
   Ajouter `POINTEUSES_KEY` au `.env`.
2. Agent 1.6.0, avec `truesight-pointeuse.exe` dans le même paquet : je le construis
   (`agent/build.ps1`, signé), Haja le téléverse ; la mise à jour automatique le diffuse.
3. Staging Odoo (§ 6.6), puis TrueSight : les deux pointeuses de Sahloul, « Tester la lecture »,
   puis activation.
4. Ensuite : Tana passe sur TrueSight (on arrête le relais lancé à la main), puis le Maroc quand sa
   pointeuse sera achetée.
5. Odoo en production : sur GO de Haja, quand `mcm_pointage` et `mcm_pointage_zkteco` y partent et
   que la question légale tunisienne est réglée (§ 9).

## 9. À régler par Haja

**Avant de construire (facultatif)**
- **Identification des pointeuses de Sahloul** : une commande TrueSight en lecture seule, sur un seul
  PC de Sahloul, rendant modèle, firmware, n° de série, heure, nombres de personnes et de pointages, et
  si une Comm Key est exigée ; ni nom ni pointage. Proposée le 01/12, pas accordée à ce jour. Avec pyzk,
  qui lit déjà de nombreux modèles, le risque qu'elle couvrait est faible : sans elle, le premier
  contact est « Tester la lecture » de l'agent 1.6.0 (mode `identification`).

**Hors construction**

- **Cadre légal tunisien** : d'après la recherche du 23/09/2026 (pas un avis d'avocat), envoyer des
  données personnelles hors de Tunisie demande l'autorisation expresse de l'INPDP. Cela bloque la
  production pour la Tunisie, pas les essais techniques sur le staging. Passer par TrueSight n'y change
  rien.
- **Heure des pointeuses de Sahloul** (Tunis ou Paris) : en hiver, les deux ont la même heure, on ne
  peut pas le déduire ; à demander sur place avant de régler le fuseau de l'horloge dans Odoo.
- **Comm Key** : en poser une sur les pointeuses (sur place) protégerait leur mémoire ; TrueSight saura
  la fournir.
- **Destinataires des alertes** : le canal n8n actuel de TrueSight.

## 10. Choix faits par Claude (à vérifier)

- Agent sans tampon local : la pointeuse et le `last_seq` d'Odoo suffisent, avec l'empreinte des 10
  premiers pointages pour détecter une mémoire vidée ou réécrite (renvoi complet depuis la date de
  reprise).
- Erreurs d'Odoo : 401, 404 et refus 409 = erreur de réglage (pointeuse bloquée) ; le reste = passager.
- Alertes : réglage bloqué, 1 h d'échecs de PC qui ont réellement essayé, mémoire de la pointeuse à
  90 % ; aucune alerte pour l'attente d'un PC.
- PC candidats repérés par leur IP locale (nouvelle remontée de l'agent) **et** leur emplacement,
  plutôt que par essais successifs seuls ou par un nouvel emplacement « Sahloul ».
- Ordre : titulaire, puis PC ayant déjà réussi, puis les autres par nom.
- Durées : intervalle 5 min, réservation 4 min, pauses 5 min / 15 min / 24 h, alerte après 1 h
  d'échecs, mémoire à 90 %.
- Remise à l'heure désactivée par défaut (règle : rien n'est écrit sur une pointeuse sans l'accord de
  Haja).
- Réglages des pointeuses dans TrueSight, pas dans Odoo (Odoo ne peut pas redonner un jeton).
- Jetons chiffrés en base avec une clé du `.env`.
- R8 : on peut créer une pointeuse sans jeton ni adresse Odoo, inactive, et la tester avant de la
  mettre en service ; une synchro ne part jamais sans les deux.
- R9 : « À jour » seulement si la dernière réussite date de moins de intervalle + 240 s + 60 s ;
  sinon « En retard », sans alerte.
- R10 : changer IP, port ou Comm Key, « Synchroniser maintenant » et « Remettre en route » lèvent les
  pauses ; un test raté ne pénalise jamais la pointeuse ni le PC.
- R11 : la tâche porte `expires_in_s` et l'agent la borne avec son horloge monotone, pas avec l'heure
  du PC (qui peut être fausse).
- R12 : une mise à jour annoncée ne retient pas les tâches ; on accepte d'en perdre parfois une
  pendant la bascule plutôt que de bloquer une pointeuse sur un PC qui ne se met pas à jour.

## 11. Laissé au constructeur

- Découpage du code serveur (nouveau module, blueprint) et de l'agent, noms internes.
- Rendu exact de la page Pointeuses, dans le style existant.
- Manière de rattacher l'alerte « pointeuse » au mécanisme d'alertes et d'envoi à n8n existant (la
  table `alerts` est aujourd'hui liée à un poste).
- Purge des tentatives de plus de 30 jours (dans la purge quotidienne existante).
- Prise en compte de la bibliothèque `cryptography` dans l'image Docker du serveur.
- Construction du programme `truesight-pointeuse.exe` à côté de l'agent (second point d'entrée
  PyInstaller, signé comme l'agent) et forme exacte de son entrée / sortie JSON.
