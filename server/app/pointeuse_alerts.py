"""Alertes des pointeuses, par le canal n8n existant.

La table ``alerts`` exige un poste : une alerte de pointeuse vit donc sur la
ligne ``Pointeuse`` elle-même (``alert_failure_at``, ``alert_memory_at``,
``alert_blocked_at``). Posée une seule fois, elle n'est notifiée qu'une fois ;
elle s'efface quand la cause disparaît (synchro réussie, « Remettre en route »).
"""
from __future__ import annotations

from datetime import datetime

from flask import current_app

from . import alerts
from .models import Pointeuse, utcnow

_FIELDS = {
    "echec": "alert_failure_at",
    "memoire": "alert_memory_at",
    "reglage": "alert_blocked_at",
}


def raise_alert(p: Pointeuse, kind: str, value, threshold, now: datetime | None = None) -> None:
    """Pose l'alerte ``kind`` et prévient n8n, sauf si elle est déjà posée."""
    field = _FIELDS[kind]
    if getattr(p, field) is not None:
        return
    setattr(p, field, now if now is not None else utcnow())
    # Appel par le module : les tests remplacent alerts._notify_n8n.
    alerts._notify_n8n(current_app, f"pointeuse_{kind}", p.name, None, value, threshold)


def clear_alert(p: Pointeuse, kind: str) -> None:
    """Efface l'alerte ``kind`` (une nouvelle cause pourra la reposer)."""
    setattr(p, _FIELDS[kind], None)
