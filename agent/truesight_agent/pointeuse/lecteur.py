"""Lancement du programme de lecture des pointeuses (processus séparé, licence GPL).

Ce module ne l'importe jamais : il le lance en sous-processus. La demande (dont la
Comm Key) passe par l'entrée standard, jamais par la ligne de commande.
"""
import json
import os
import subprocess
import sys

from truesight_agent.config import is_frozen

CREATE_NO_WINDOW = 0x08000000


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
        raise LecteurErreur("pointeuse_erreur",
                            "Le programme de lecture s'est arrêté (code %s)" % res.returncode)
    try:
        data = json.loads(res.stdout)
    except ValueError:
        raise LecteurErreur("pointeuse_erreur", "Réponse du programme de lecture illisible") from None
    if not isinstance(data, dict):
        raise LecteurErreur("pointeuse_erreur", "Réponse du programme de lecture illisible")
    return data
