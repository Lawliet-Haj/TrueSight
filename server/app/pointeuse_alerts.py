"""Alertes des pointeuses, par le canal n8n existant.

La table ``alerts`` exige un poste : une alerte de pointeuse vit donc sur la
ligne ``Pointeuse`` elle-même (``alert_failure_at``, ``alert_memory_at``,
``alert_blocked_at``). Posée une seule fois, elle n'est notifiée qu'une fois ;
elle s'efface quand la cause disparaît (synchro réussie, « Remettre en route »).

L'envoi à n8n attend la VALIDATION de la transaction qui pose l'alerte : jamais
de requête HTTP pendant que des verrous de ligne sont tenus (un n8n lent
bloquerait les battements de tout le parc), et rien n'est envoyé pour une
écriture annulée. La file vit dans ``session.info`` ; elle part à la fin de la
transaction racine validée (``after_transaction_end`` : verrous levés,
connexion rendue au pool) et elle est jetée sinon.
"""
from __future__ import annotations

import logging
from datetime import datetime

from flask import current_app
from sqlalchemy import event

from . import alerts
from .extensions import db
from .models import Pointeuse, utcnow

_logger = logging.getLogger("truesight.pointeuses")

_FIELDS = {
    "echec": "alert_failure_at",
    "memoire": "alert_memory_at",
    "reglage": "alert_blocked_at",
}
_QUEUE = "pointeuse_alerts.queue"      # posées dans la transaction en cours
_TO_SEND = "pointeuse_alerts.to_send"  # transaction validée : à envoyer


def raise_alert(p: Pointeuse, kind: str, value, threshold, now: datetime | None = None) -> None:
    """Pose l'alerte ``kind`` et prévoit l'envoi à n8n, sauf si elle est déjà posée.

    L'envoi part après la validation de la transaction, jamais avant.
    """
    field = _FIELDS[kind]
    if getattr(p, field) is not None:
        return
    setattr(p, field, now if now is not None else utcnow())
    db.session.info.setdefault(_QUEUE, []).append(
        (f"pointeuse_{kind}", p.name, value, threshold))


def clear_alert(p: Pointeuse, kind: str) -> None:
    """Efface l'alerte ``kind`` (une nouvelle cause pourra la reposer)."""
    setattr(p, _FIELDS[kind], None)


@event.listens_for(db.session, "after_commit")
def _committed(session) -> None:
    # Validée en base : la file partira à la fin de la transaction.
    session.info[_TO_SEND] = session.info.pop(_QUEUE, [])


@event.listens_for(db.session, "after_transaction_end")
def _send_committed(session, transaction) -> None:
    if transaction.parent is not None:
        return  # sous-transaction (celle du flush, pendant la validation) : pas la fin
    # Transaction non validée (annulée, fermée) : ses alertes sont jetées.
    session.info.pop(_QUEUE, None)
    for alert_type, name, value, threshold in session.info.pop(_TO_SEND, ()):
        try:
            # Appel par le module : les tests remplacent alerts._notify_n8n.
            alerts._notify_n8n(current_app, alert_type, name, None, value, threshold)
        except Exception:  # noqa: BLE001 - jamais d'erreur après une validation réussie
            _logger.exception("pointeuses : alerte %s non transmise à n8n", alert_type)
