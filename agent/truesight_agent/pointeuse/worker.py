"""Fil des pointeuses : exécute, une à la fois, les tâches reçues avec le battement, et en
envoie le compte rendu au serveur TrueSight.

Rien ne remonte de ce fil : une panne ici n'arrête jamais le battement ni l'agent. Le
journal ne porte ni jeton, ni Comm Key, ni nom, ni pointage (seulement le type d'une
exception inattendue).

Durée (décision R11) : l'instant de réception de chaque tâche est noté sur l'horloge
MONOTONE du PC ; la tâche doit finir avant réception + `expires_in_s` - 30 s - 2 s. Une
tâche restée trop longtemps en file (derrière une autre) part en « délai » sans lecture.
L'horloge murale du PC n'est jamais consultée.
"""
import logging
import queue
import threading
import time
from collections import OrderedDict

from truesight_agent.pointeuse import tache

_logger = logging.getLogger("truesight.pointeuse")

_IDS_RETENUS = 500   # identifiants de tâches déjà reçues gardés pour le dédoublonnage


class PointeuseWorker:
    def __init__(self, client, executer=tache.executer, monotonic=time.monotonic):
        self._client = client
        self._executer = executer
        self._monotonic = monotonic
        self._file: queue.Queue = queue.Queue()
        self._vus: OrderedDict = OrderedDict()
        self._verrou = threading.Lock()

    def submit(self, jobs) -> None:
        """Met en file les tâches reçues avec l'instant de réception ; un `job_id` déjà
        reçu est ignoré. Ne lève pas."""
        try:
            recu = self._monotonic()
            for job in jobs or []:
                if not isinstance(job, dict) or not job.get("job_id"):
                    continue
                job_id = str(job["job_id"])
                with self._verrou:
                    if job_id in self._vus:
                        continue
                    self._vus[job_id] = True
                    while len(self._vus) > _IDS_RETENUS:
                        self._vus.popitem(last=False)
                self._file.put((job, recu))
        except Exception as exc:  # noqa: BLE001 - jamais bloquant pour le battement
            _logger.error("Tâches de pointeuse non prises en compte (%s).", type(exc).__name__)

    def run(self, stop_event: threading.Event) -> None:
        """Boucle du fil : une tâche à la fois, jusqu'à l'arrêt de l'agent."""
        while not stop_event.is_set():
            try:
                job, recu = self._file.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self._traiter(job, recu)
            except Exception as exc:  # noqa: BLE001 - filet ultime
                _logger.error("Tâche de pointeuse : erreur inattendue (%s).", type(exc).__name__)

    def _rapport(self, job: dict, recu: float) -> dict:
        try:
            limite = tache.limite_monotone(job, recu)
        except ValueError:
            return tache.compte_rendu(False, "pointeuse_erreur", tache.MESSAGE_SANS_DUREE)
        if self._monotonic() >= limite:
            # Réservation presque finie avant même de commencer : on ne lit pas.
            return tache.compte_rendu(False, "pointeuse_erreur", tache.MESSAGE_DELAI)
        return self._executer(job, recu)

    def _traiter(self, job: dict, recu: float) -> None:
        job_id = str(job["job_id"])
        try:
            rapport = self._rapport(job, recu)
        except Exception as exc:  # noqa: BLE001 - un compte rendu part quoi qu'il arrive
            rapport = tache.compte_rendu(
                False, "pointeuse_erreur",
                "Erreur inattendue de l'agent (%s)" % type(exc).__name__)
        _logger.info(
            "Pointeuse %s (tâche %s, %s) : %s%s", job.get("name"), job_id, job.get("kind"),
            "réussie" if rapport.get("ok") else rapport.get("error_kind"),
            "" if rapport.get("ok") else " - %s" % rapport.get("message"))
        try:
            res = self._client.report_pointeuse_job(job_id, rapport)
            if not res.ok:
                _logger.warning("Compte rendu de la tâche %s refusé : %s", job_id, res.error)
        except Exception as exc:  # noqa: BLE001 - AuthError comprise : le battement réenrôle
            _logger.warning("Compte rendu de la tâche %s non envoyé (%s).",
                            job_id, type(exc).__name__)
