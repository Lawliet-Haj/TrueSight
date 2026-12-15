"""Paquet de l'agent Windows TrueSight.

L'agent interroge (poll) le serveur en HTTPS sortant ; il n'écoute jamais.
Il collecte l'inventaire matériel/logiciel, envoie des métriques (heartbeat),
récupère les commandes en attente et renvoie leurs résultats.
"""

# Version de l'agent. 1.4.5 : CORRECTIF AUTO-UPDATE — le script de bascule ne
# recevait pas les garde-fous validés sur l'installeur : Start-Service sans
# ré-essais (le SCM refuse souvent le 1er démarrage) faisait conclure à un échec
# et déclenchait un ROLLBACK silencieux, donc la mise à jour ne prenait jamais.
# Ajout : service désactivé avant arrêt (l'action de reprise le relançait en
# pleine bascule), taskkill /F /T, attente des processus, copie et démarrage
# ré-essayés, journal explicite, script écrit avec BOM UTF-8.
# 1.4.4 : long-polling des commandes (le serveur relâche
# l'agent dès qu'il y a du travail → prise en main quasi immédiate ; repli
# automatique sur le sondage simple si un intermédiaire coupe les requêtes longues).
# 1.4.3 : presse-papiers partagé (texte) pendant le bureau à
# distance — lecture/écriture du presse-papiers du poste (CF_UNICODETEXT).
# 1.4.2 : encodage JPEG accéléré — turbojpeg.dll (libjpeg-turbo)
# EMBARQUÉE dans le paquet (avant : repli Pillow 5-10× plus lent → latence et CPU
# inutiles sur le bureau à distance). 1.4.1 : décodage UTF-8 des sorties PowerShell des collecteurs
# (services + Defender) — corrige un UnicodeDecodeError (cp1252) sur les noms de
# services accentués. 1.4.0 : collecte de l'état des services Windows au heartbeat
# (supervision + auto-remédiation côté serveur). 1.3.2 : préférence IPv4 pour les connexions
# (corrige les échecs ~50 % quand le serveur est en double pile A+AAAA et que l'IPv6
# du poste est cassée — cause de l'« écran noir » intermittent). 1.3.1 : connexion
# wss au relais ré-essayée (4 tentatives + backoff). 1.3.0 : transfert de fichiers
# (explorateur, download trame 0x20, upload base64 ; droits de l'utilisateur
# 1.5.14 : EN PRISE DE MAIN ÉLEVÉE, LES CLICS TOMBENT SUR L'ÉCRAN QU'ON VOIT.
# Cette capture passe par DXGI, qui numérote les SORTIES d'un adaptateur, alors
# que les clics étaient placés d'après la liste GDI — celle qu'affiche le
# viewer. Rien n'impose le même ordre aux deux (sur le poste de l'auteur, la
# sortie DXGI 0 est l'écran n° 2 de la liste) : on regardait donc un écran et on
# cliquait sur un autre, parfois même à une autre échelle. Seule la barre des
# tâches avait l'air de répondre, Windows 11 la dessinant au même endroit sur
# chaque écran. L'écran capturé est désormais repéré par la position que DXGI
# donne lui-même (DesktopCoordinates) ; la surcouche curseur suit ce repère.
# 1.5.13 : la PRISE DE MAIN ELEVEE devient le DEFAUT. Elle etait posee apres
# coup, par commande, sur les postes deja en service : tout poste enrole ensuite
# arrivait donc sans, et le symptome se redecouvrait machine par machine (« je
# vois la fenetre, mes clics ne passent pas »). Un defaut qu'il faut se rappeler
# de poser n'est pas un defaut. Un config.ini qui porte explicitement
# « remote_elevated = false » reste respecte, et le repli sur le compagnon en cas
# d'echec du helper SYSTEM est inchange. Premiers tests de l'agent avec ce
# changement (agent/tests), eprouves sur les deux bords.
# 1.5.12 : les interpreteurs sont lances par leur CHEMIN ABSOLU. « powershell »
# et « cmd » passes par leur nom nu laissaient CreateProcess les chercher dans le
# PATH, qui n'est pas celui d'une session interactive quand on est un SERVICE :
# sur un poste, TOUTE commande PowerShell echouait en « [WinError 5] Acces
# refuse » alors que le meme binaire, appele par son chemin complet depuis ce
# meme agent, s'executait parfaitement. Le poste n'y etait pour rien.
# 1.5.11 : CORRECTIF DE MA REGRESSION 1.5.8 — boucle de reprise. Un index
# d'ecran hors limites etait accepte tel quel (poste a UN ecran recevant « ecran
# 2 ») : la capture retombait sur l'ecran 0, l'ecart etait donc perpetuel et, en
# mode eleve ou un changement d'ecran termine la session, celle-ci redemarrait
# toutes les deux secondes — plus rien n'etait cliquable. L'index est desormais
# BORNE au nombre reel d'ecrans, l'ecran choisi SURVIT a la reprise (fichier
# d'etat perissable, 120 s), une lecture de bureau qui echoue n'est plus prise
# pour une bascule, et le viewer arrete la session au-dela de 5 reprises en 30 s
# au lieu de tourner a vide en silence.
# 1.5.10 : LE CLIC ATTEINT ENFIN L'INVITE UAC. L'injection se faisait depuis le
# thread de reception ; or SendInput cible le bureau du thread APPELANT et
# SetThreadDesktop REFUSE de basculer un thread qui possede deja une fenetre, un
# hook ou un apartment COM. L'attache echouait donc en silence — le code
# journalisait « re-attachee au bureau Winlogon » SANS regarder le resultat — et
# les clics partaient sur le bureau Default pendant que l'image, capturee par un
# autre thread bien attache, montrait l'invite. D'ou « je vois l'UAC mais je ne
# peux pas cliquer dessus ». L'injection tourne desormais dans un thread DEDIE
# qui ne possede rien, et l'echec d'attache est journalise en ERREUR.
# 1.5.9 : LE MODE ELEVE N'AVAIT JAMAIS PU DEMARRER. Le lanceur demandait
# win32security.TOKEN_ADJUST_SESSIONID, constante qui vit dans win32con : chaque
# tentative levait un AttributeError avant la premiere ligne utile, donc la
# session retombait TOUJOURS sur le compagnon (droits de l'utilisateur) — invite
# UAC inclicquable, et invisible des que le bureau securise est actif. Le journal
# de l'agent le disait mot pour mot. Corrige, plus DestroyEnvironmentBlock (qui
# n'existe pas non plus dans pywin32) et un repli desormais journalise en ERREUR.
# Meme version : le cooldown d'auto-update SURVIT au redemarrage du service
# (fichier update-attempts.json, recul 10 min -> 20 -> 40, plafond 24 h). Un
# poste ou le nouveau service ne demarre pas re-telechargeait sinon le paquet
# de 37 Mo toutes les 45 s, indefiniment : le compteur vivait en memoire, que
# la bascule remettait a zero en redemarrant l'agent.
# 1.5.8 : l'invite UAC apparait enfin cote operateur. En prise de main elevee, la
# capture DXGI est liee au bureau choisi a sa creation : chaque bascule (invite
# UAC sur le bureau securise, verrouillage, changement d'ecran) obligeait l'agent
# a terminer la session. Le relais fermait alors le viewer avec le code 1000, lu
# comme une fin NORMALE : le navigateur ne revenait jamais. L'agent ANNONCE
# desormais la bascule (message « resume ») et le viewer reprend en 350 ms sur un
# helper neuf attache au bon bureau, en reappliquant l'ecran choisi.
# 1.5.7 : une commande lancee dans la session utilisateur remonte son VRAI code de
# retour (on attend le process). Avant, elle annoncait 0 des que le lancement avait
# reussi — un process qui echouait aussitot passait pour un succes.
# 1.5.6 : les actions rapides Verrouiller / Deconnecter / Message s'executent
# desormais DANS la session de la personne (champ run_as). Lancees depuis la
# session 0 du service, elles agissaient sur un bureau invisible : elles ne
# faisaient donc rien du tout.
# 1.5.5 : PRISE DE MAIN ELEVEE (option remote_elevated) : la session tourne dans un
# helper SYSTEM place dans la session console, seul moyen de CLIQUER dans une
# fenetre elevee (invite UAC, installeur). Presse-papiers, fichiers, audio et
# bandeau dependent desormais de la PRESENCE d'un utilisateur, non du mode de capture.
# 1.5.4 : les RACCOURCIS (Ctrl+C, Ctrl+V...) fonctionnent enfin a distance. Le
# caractere joint au message faisait ignorer le code de touche, et l'injection
# Unicode ne se combine pas avec les modificateurs : le poste recevait un « c »
# litteral, jamais un copier. Garde-fou pose aussi cote agent.
# 1.5.3 : le TERMINAL tourne desormais avec les droits SYSTEM (dans le service),
# comme le canal de commandes. Il etait confie au compagnon, donc lance sous
# l'identite de l'utilisateur connecte. Repli automatique si ConPTY echoue.
# 1.5.2 : le bandeau de prise en main devient DISCRET — pastille grise ajustee au
# texte, en bas a droite au-dessus de la barre des taches, au lieu d'un bandeau
# rouge centre en haut de l'ecran.
# 1.5.1 : la remontee de position du curseur (25/s) est coupable quand le viewer
# pilote — il dessine son curseur localement. Autant de prises du verrou de la
# socket en moins au detriment des trames d'ecran (message set_cursor_reports).
# 1.5.0 : BANDEAU DE CONFIDENTIALITE sur le poste pendant toute la prise en main
# (nomme l'administrateur), + le selecteur d'ecran n'est plus perdu selon l'ordre
# de connexion, + l'ecran de confidentialite repare (il n'avait jamais fonctionne).
# 1.4.9 : l'empreinte materielle de 1.4.8 revenait toujours VIDE — WMI passe par
# COM, qui doit etre initialise dans le thread appelant (CoInitialize manquant).
# 1.4.8 : envoie une EMPREINTE MATERIELLE a l'enrolement (UUID SMBIOS / serie
# BIOS). Deux postes clones partagent le meme MachineGuid : ils reclamaient le
# meme enregistrement et se volaient le jeton en boucle (401 sans fin).
# 1.4.7 : l'auto-update pouvait enfin s'appliquer — le script de bascule etait
# lance avec DETACHED_PROCESS, ce qui prive powershell.exe de console : le
# processus mourait sans executer une ligne (donc sans journal). Depuis toujours.
# 1.4.6 : CORRECTIF MAJEUR de la prise en main — la socket TLS n'est plus lue
# et écrite par deux threads à la fois (OpenSSL ne le supporte pas : l'état TLS
# se corrompait et la session tombait au hasard, de 5 s à quelques minutes).
# Ajoute aussi le bridage automatique selon le débit réellement obtenu et un cap
# de résolution sur le plus grand côté (les écrans portrait n'étaient pas réduits).
# connecté). 1.2.0 : collecte enrichie des correctifs Windows en attente (KB,
# titre, sévérité, taille, type, redémarrage requis). 1.1.3 : écoute du son
# système (WASAPI loopback). 1.1.2 : navigation à distance (curseur, verrou
# saisie, Ctrl+Alt+Suppr, lock sortie, écran de confidentialité). 1.1.1 : capture
# DXGI (écran noir au login). Un numéro supérieur déclenche l'auto-update.
# 1.6.1 : la remise à l'heure d'une pointeuse est vérifiée sur une NOUVELLE connexion
# (la X628-C de Tana ne montre sa nouvelle heure qu'à la connexion suivante : elle
# passait à tort pour « sans effet », essai du 15/12/2026).
__version__ = "1.6.1"

# Nom du service Windows (référencé par service.py et install-service.ps1).
SERVICE_NAME = "TrueSightAgent"
