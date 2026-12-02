"""Lancement du programme de lecture des pointeuses (processus séparé, licence GPL).

Ce module ne l'importe jamais : il le lance en sous-processus. La demande (dont la
Comm Key) passe par l'entrée standard, jamais par la ligne de commande.

Quand le programme s'arrête en erreur ou rend une sortie illisible, la fin de sa sortie
d'ERREUR va dans le journal local de l'agent pour le diagnostic, jamais dans le compte
rendu envoyé au serveur. Sa sortie standard (noms, pointages) n'est jamais journalisée.
"""
import json
import logging
import os
import subprocess
import sys

from truesight_agent.config import is_frozen

CREATE_NO_WINDOW = 0x08000000
FIN_STDERR = 300     # caractères de la fin de la sortie d'erreur gardés dans le journal

_logger = logging.getLogger("truesight.pointeuse")


class LecteurErreur(Exception):
    def __init__(self, kind: str, message: str = ""):
        super().__init__(message or kind)
        self.kind = kind


def helper_command() -> list:
    if is_frozen():
        return [os.path.join(os.path.dirname(sys.executable), "pointeuse", "truesight-pointeuse.exe")]
    return [sys.executable, "-m", "truesight_pointeuse"]


def lire(request: dict, timeout_s: float, run=subprocess.run) -> dict:
    kw = {}
    if sys.platform == "win32":
        kw["creationflags"] = CREATE_NO_WINDOW
    try:
        res = run(helper_command(), input=json.dumps(request), capture_output=True, text=True,
                  encoding="utf-8", timeout=timeout_s, **kw)
    except subprocess.TimeoutExpired:
        raise LecteurErreur("pointeuse_erreur", "Le programme de lecture a dépassé le délai") from None
    except OSError:
        raise LecteurErreur("pointeuse_erreur", "Programme de lecture introuvable") from None
    if res.returncode != 0:
        _journaliser_stderr(res, request, "arrêt avec le code %s" % res.returncode)
        raise LecteurErreur("pointeuse_erreur",
                            "Le programme de lecture s'est arrêté (code %s)" % res.returncode)
    try:
        data = json.loads(res.stdout)
    except (TypeError, ValueError):
        data = None
    if not isinstance(data, dict):
        _journaliser_stderr(res, request, "sortie illisible")
        raise LecteurErreur("pointeuse_erreur", "Réponse du programme de lecture illisible")
    return data


def _journaliser_stderr(res, request, motif: str) -> None:
    """Fin de la sortie d'erreur du programme, dans le journal LOCAL seulement.

    Le programme n'écrit jamais la Comm Key (pyzk sans mode bavard, demande lue sur
    l'entrée standard) ; elle est masquée ici par précaution, avant de couper la fin."""
    try:
        texte = getattr(res, "stderr", None)
        texte = texte[-10000:] if isinstance(texte, str) else ""
        cle = request.get("comm_key") if isinstance(request, dict) else None
        if cle not in (None, "", 0, "0"):
            texte = texte.replace(str(cle), "***")
        fin = texte[-FIN_STDERR:].strip()
        _logger.warning("Programme de lecture des pointeuses : %s ; fin de sa sortie "
                        "d'erreur : %r", motif, fin or "(vide)")
    except Exception:  # noqa: BLE001 - le diagnostic ne casse jamais la tâche
        pass
