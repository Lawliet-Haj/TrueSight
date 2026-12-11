"""Exécution d'une tâche de pointeuse confiée par le serveur TrueSight (spec § 6.2, § 6.4).

`sync` : `hello` à Odoo → lecture de la pointeuse par le programme à part → envoi des
pointages à Odoo par lots → compte rendu. `test` : lecture en mode `identification`, sans
Odoo. Sans tampon local : la pointeuse garde tout, Odoo retient `last_seq`.

Le jeton Odoo et la Comm Key ne vivent qu'en mémoire le temps de la tâche. Le compte rendu
ne contient ni jeton, ni Comm Key, ni nom, ni pointage : un message d'erreur inattendue ne
porte que le TYPE de l'exception (son texte peut citer une heure de pointage ou le jeton).

Durée (décision R11) : la tâche est bornée par l'horloge MONOTONE du PC, à partir de
l'instant où elle a été reçue et de `expires_in_s` (durée de la réservation donnée par le
serveur). L'horloge murale du PC n'est jamais lue : elle peut avoir des heures d'écart, et
deux PC liraient alors la même pointeuse en même temps. `deadline` n'est qu'informatif.
"""
import math
import time
from datetime import datetime, timedelta

from truesight_agent.pointeuse import envoi, lecteur
from truesight_agent.pointeuse.odoo import OdooErreur, OdooPointeuse

MARGE_S = 30          # tâche abandonnée 30 s avant la fin de la réservation
TRANSIT_S = 2         # trajet de la tâche, du serveur au PC (décision R11)
CONNEXION_S = 10      # connexion à la pointeuse
APPEL_ODOO_S = 60     # délai d'un appel à Odoo, borné par le temps restant
SEUIL_HORLOGE_S = 60  # seuil de remise à l'heure par défaut
MESSAGE_DELAI = "Délai de la tâche dépassé (fin de la réservation proche)"
MESSAGE_SANS_DUREE = "Tâche sans durée de réservation lisible (expires_in_s)"
MESSAGE_REMISE_SANS_EFFET = ("Remise à l'heure sans effet : la pointeuse a accusé réception "
                             "mais son horloge n'a pas changé")
_ERREURS_LECTURE = {"pointeuse_injoignable", "pointeuse_refuse", "pointeuse_erreur"}


class _Echec(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


def compte_rendu(ok: bool = False, error_kind=None, message=None) -> dict:
    """Corps du compte rendu (spec § 6.4 + `record_capacity`), vide."""
    return {"ok": ok, "error_kind": error_kind, "message": message,
            "serial": None, "device_name": None, "firmware": None,
            "record_count": None, "user_count": None, "record_capacity": None,
            "fingerprint": None, "full_resend": None,
            "sent": None, "created": None, "already": None, "anomalies": None, "bad_clock": None,
            "clock_offset_s": None, "clock_set": None, "duration_s": None}


def limite_monotone(job: dict, recu: float) -> float:
    """Instant, sur l'horloge MONOTONE du PC, où la tâche doit s'arrêter : réception +
    durée de la réservation - 30 s - 2 s de trajet (décision R11). Lève ValueError si
    `expires_in_s` est absent ou n'est pas une durée positive."""
    duree = job.get("expires_in_s")
    if (isinstance(duree, bool) or not isinstance(duree, (int, float))
            or not math.isfinite(duree) or duree <= 0):
        raise ValueError(MESSAGE_SANS_DUREE)
    return recu + duree - MARGE_S - TRANSIT_S


def executer(job: dict, recu: float | None = None, lire=lecteur.lire,
             odoo_factory=OdooPointeuse, monotonic=time.monotonic) -> dict:
    """Exécute une tâche et rend son compte rendu. Ne lève JAMAIS.

    `recu` : instant de réception de la tâche sur `monotonic` (le fil des pointeuses le
    note à l'arrivée du battement) ; à défaut, le début de l'exécution."""
    rapport = compte_rendu()
    debut = None
    try:
        debut = monotonic()
        try:
            limite = limite_monotone(job, debut if recu is None else recu)
        except ValueError:
            raise _Echec("pointeuse_erreur", MESSAGE_SANS_DUREE) from None
        kind = job.get("kind")
        if kind == "sync":
            _synchroniser(job, rapport, limite, monotonic, lire, odoo_factory)
        elif kind == "test":
            _tester(job, rapport, limite, monotonic, lire)
        else:
            raise _Echec("pointeuse_erreur", "Tâche de nature inconnue")
        # Réussie ; le seul message d'une réussite est la remise à l'heure restée sans effet.
        rapport.update(ok=True, error_kind=None)
    except _Echec as echec:
        rapport.update(ok=False, error_kind=echec.kind, message=echec.message)
    except Exception as exc:  # noqa: BLE001 - jamais d'exception qui remonte
        rapport.update(ok=False, error_kind="pointeuse_erreur",
                       message="Erreur inattendue de l'agent (%s)" % type(exc).__name__)
    try:
        rapport["duration_s"] = round(monotonic() - debut, 2)
    except Exception:  # noqa: BLE001
        pass
    return rapport


def _reste(limite: float, monotonic) -> float:
    """Secondes restantes avant la limite ; aucune → échec « délai »."""
    reste = limite - monotonic()
    if reste <= 0:
        raise _Echec("pointeuse_erreur", MESSAGE_DELAI)
    return reste


def _lire(job: dict, mode: str, cible, set_clock: bool, limite: float, monotonic,
          lire) -> dict:
    seuil = job.get("clock_threshold_s")
    demande = {"ip": job.get("ip"), "port": job.get("port") or 4370,
               "comm_key": job.get("comm_key") or 0, "timeout_s": CONNEXION_S,
               "mode": mode, "target_device_time": cible, "set_clock": set_clock,
               "clock_threshold_s": SEUIL_HORLOGE_S if seuil is None else seuil}
    try:
        sortie = lire(demande, _reste(limite, monotonic))
    except lecteur.LecteurErreur as exc:
        raise _Echec(exc.kind, str(exc)) from None
    if not isinstance(sortie, dict):
        raise _Echec("pointeuse_erreur", "Réponse du programme de lecture illisible")
    return sortie


def _copier(rapport: dict, sortie: dict) -> None:
    """Ce que la pointeuse a dit d'elle-même (jamais les personnes ni les pointages)."""
    for cle in ("serial", "device_name", "firmware", "record_count", "user_count",
                "record_capacity", "clock_offset_s"):
        rapport[cle] = sortie.get(cle)
    rapport["clock_set"] = bool(sortie.get("clock_set"))
    if sortie.get("clock_set_ignored"):
        rapport["message"] = MESSAGE_REMISE_SANS_EFFET


def _verifier(sortie: dict) -> None:
    if not sortie.get("ok"):
        kind = sortie.get("error_kind")
        raise _Echec(kind if kind in _ERREURS_LECTURE else "pointeuse_erreur",
                     str(sortie.get("message") or "Lecture de la pointeuse en échec"))


def _tester(job: dict, rapport: dict, limite: float, monotonic, lire) -> None:
    """Test de lecture : identification seule, sans Odoo, jamais de remise à l'heure."""
    sortie = _lire(job, "identification", None, False, limite, monotonic, lire)
    _copier(rapport, sortie)
    _verifier(sortie)


def _delai_odoo(limite: float, monotonic) -> float:
    """Délai d'un appel à Odoo : il ne doit pas déborder la limite. La réservation n'a
    pas de grâce côté serveur : un appel qui dure la ferait passer à un autre PC et ce
    compte rendu recevrait 409. Plus de temps → échec « délai »."""
    return min(APPEL_ODOO_S, _reste(limite, monotonic))


def _bonjour(odoo, limite: float, monotonic) -> tuple:
    try:
        bonjour = odoo.hello(timeout=_delai_odoo(limite, monotonic))
    except OdooErreur as exc:
        raise _Echec(exc.kind, str(exc)) from None
    try:
        reprise = datetime.strptime(bonjour["import_from"], "%Y-%m-%d")
        maintenant = datetime.strptime(bonjour["target_device_time"], envoi.FORMAT)
        last_seq = int(bonjour.get("last_seq") or 0)
    except (KeyError, TypeError, ValueError):
        raise _Echec("pointeuse_erreur", "Réponse d'Odoo illisible (hello)") from None
    return reprise, maintenant, last_seq, bonjour["target_device_time"]


def _fermer(odoo) -> None:
    """Ferme la session HTTP du client Odoo de la tâche (une par tâche)."""
    fermer = getattr(odoo, "close", None)
    if callable(fermer):
        try:
            fermer()
        except Exception:  # noqa: BLE001 - ne masque jamais le compte rendu
            pass


def _synchroniser(job: dict, rapport: dict, limite: float, monotonic, lire,
                  odoo_factory) -> None:
    _reste(limite, monotonic)
    if not job.get("odoo_token"):
        raise _Echec("odoo_refuse", "Aucun jeton Odoo pour cette pointeuse")
    odoo = odoo_factory(job.get("odoo_url"), job.get("odoo_token"))
    try:
        _synchroniser_avec(odoo, job, rapport, limite, monotonic, lire)
    finally:
        _fermer(odoo)


def _synchroniser_avec(odoo, job: dict, rapport: dict, limite: float, monotonic,
                       lire) -> None:
    # 1. Ce qu'Odoo attend : heure juste, dernier pointage reçu, date de reprise.
    reprise, maintenant, last_seq, cible = _bonjour(odoo, limite, monotonic)

    # 2. Lecture de la pointeuse (l'heure en dernier ; remise à l'heure si demandée).
    sortie = _lire(job, "lecture", cible, bool(job.get("set_clock")), limite, monotonic, lire)
    _copier(rapport, sortie)
    _verifier(sortie)
    records, users = sortie.get("records"), sortie.get("users")
    if not isinstance(records, list) or not isinstance(users, list):
        # Rien n'est envoyé à Odoo ; le message dit d'où vient le problème.
        raise _Echec("pointeuse_erreur", "Réponse du programme de lecture incomplète")
    rapport["record_count"] = len(records)

    # 3. Mémoire vidée ou réécrite → renvoi complet depuis la date de reprise.
    empreinte = envoi.empreinte(records)
    precedente = job.get("previous_fingerprint")
    nombre_avant = job.get("previous_record_count")
    full_resend = bool(precedente and empreinte != precedente) or bool(
        isinstance(nombre_avant, int) and nombre_avant and len(records) < nombre_avant)
    rapport["fingerprint"], rapport["full_resend"] = empreinte, full_resend

    depart = envoi.point_de_depart(records, last_seq, reprise, maintenant, full_resend)
    punches = envoi.preparer(records, depart, reprise - timedelta(days=1), maintenant)
    corps = envoi.construire_envois(sortie.get("serial"), sortie.get("device_time"),
                                    records, users, punches)

    # 4. Envoi par lots ; plus de temps avant un lot → arrêt (Odoo garde ce qui est passé).
    for cle in ("sent", "created", "already", "anomalies", "bad_clock"):
        rapport[cle] = 0
    for un in corps:
        try:
            delai = _delai_odoo(limite, monotonic)
        except _Echec:
            raise _Echec("pointeuse_erreur", "%s : envoi interrompu après %d pointage(s)"
                         % (MESSAGE_DELAI, rapport["sent"])) from None
        try:
            reponse = odoo.sync(un, timeout=delai)
        except OdooErreur as exc:
            raise _Echec(exc.kind, str(exc)) from None
        if not reponse.get("ok"):
            raise _Echec("odoo_refuse", "Odoo a refusé l'envoi")
        rapport["sent"] += len(un["punches"])
        for cle in ("created", "already", "anomalies", "bad_clock"):
            rapport[cle] += int(reponse.get(cle) or 0)
