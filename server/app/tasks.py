"""Tâches de fond (cf. SPEC §7).

Un unique thread daemon :
- toutes les 60 s : passe en ``timeout`` les commandes remises dont le résultat
  n'arrivera plus — agent disparu pendant l'exécution (cf. ``command_expiry``) ;
- toutes les 60 s : évalue les règles d'alerte (offline, disk_low, cpu_high, ram_high) ;
- toutes les 60 s : libère les réservations de pointeuse restées sans compte rendu
  et tient à jour « En attente d'un PC » (cf. ``pointeuse_scheduler``) ;
- une fois par jour : purge les métriques plus anciennes que ``METRICS_RETENTION_DAYS``
  et les tentatives de pointeuse de plus de 30 jours ;
- toutes les ``WATCHDOG_PING_INTERVAL_SECONDS`` : émet un signal de vie vers une
  veille externe (cf. ``_ping_watchdog``) — seul moyen d'être alerté quand le
  superviseur lui-même est tombé.

Tout s'exécute dans un ``app.app_context()`` et n'interrompt jamais la boucle en
cas d'erreur (journalisation + continuation).
"""
import logging
import threading
import time
from datetime import timedelta

from .alerts import evaluate_all
from .command_expiry import expire_lost_commands
from .extensions import db
from .models import Metric
from .models import utcnow
from .pointeuse_scheduler import expire_leases, purge_tentatives, refresh_waiting

_logger = logging.getLogger("truesight.tasks")

_LOOP_INTERVAL_SECONDS = 60
_PURGE_INTERVAL_SECONDS = 24 * 3600

# Garde-fou : un seul thread de fond par processus.
_started = False
_lock = threading.Lock()


def start_background(app):
    """Démarre le thread de fond (idempotent par processus)."""
    global _started
    with _lock:
        if _started:
            return
        if not app.config.get("ENABLE_BACKGROUND_TASKS", True):
            _logger.info("Tâches de fond désactivées par configuration.")
            return
        _started = True

    thread = threading.Thread(
        target=_run_loop, args=(app,), name="truesight-background", daemon=True
    )
    thread.start()
    _logger.info("Thread de fond TrueSight démarré.")


def _run_loop(app):
    """Boucle principale : alertes toutes les 60 s, purge 1×/jour."""
    last_purge = 0.0
    last_ping = 0.0
    while True:
        cycle_start = time.monotonic()

        # --- Commandes perdues ---
        # AVANT les alertes : la remédiation refuse de relancer un service tant
        # qu'une commande précédente est « en vol ». Une commande perdue libérée
        # ici peut ainsi être retentée dès ce cycle.
        try:
            with app.app_context():
                expire_lost_commands()
        except Exception:  # pragma: no cover - robustesse
            _logger.exception("Erreur durant l'expiration des commandes perdues")

        # --- Évaluation des alertes ---
        # On retient si le cycle a réussi : c'est ce qui autorise le signal de
        # vie ci-dessous. Un serveur dont la base ne répond plus NE DOIT PAS
        # continuer à se déclarer en bonne santé.
        cycle_ok = True
        try:
            with app.app_context():
                evaluate_all(app)
        except Exception:  # pragma: no cover - robustesse
            cycle_ok = False
            _logger.exception("Erreur durant l'évaluation des alertes")

        # --- Pointeuses : réservations sans compte rendu, attente d'un PC ---
        try:
            with app.app_context():
                expire_leases(utcnow())
                refresh_waiting(utcnow())
        except Exception:  # robustesse : la boucle continue
            _logger.exception("Erreur durant le suivi des pointeuses")

        # --- Purge quotidienne (métriques, tentatives de pointeuse) ---
        now = time.monotonic()
        if now - last_purge >= _PURGE_INTERVAL_SECONDS:
            try:
                with app.app_context():
                    _purge_metrics(app)
            except Exception:  # pragma: no cover - robustesse
                _logger.exception("Erreur durant la purge des métriques")
            try:
                with app.app_context():
                    purge_tentatives(utcnow())
            except Exception:  # pragma: no cover - robustesse
                _logger.exception("Erreur durant la purge des tentatives de pointeuse")
            last_purge = now  # même en erreur : évite de boucler en erreur immédiate

        # --- Signal de vie vers la veille externe ---
        now = time.monotonic()
        interval = app.config.get("WATCHDOG_PING_INTERVAL_SECONDS", 300)
        if cycle_ok and (now - last_ping >= interval):
            _ping_watchdog(app)
            last_ping = now

        # --- Attente jusqu'au prochain cycle ---
        elapsed = time.monotonic() - cycle_start
        time.sleep(max(1.0, _LOOP_INTERVAL_SECONDS - elapsed))


def _ping_watchdog(app):
    """Signale à un service tiers que TrueSight est vivant ET fonctionnel.

    Best-effort : une veille injoignable ne doit JAMAIS perturber le serveur —
    on journalise en debug et on continue. L'absence de signal est justement
    l'information utile côté service tiers.
    """
    url = (app.config.get("WATCHDOG_PING_URL") or "").strip()
    if not url:
        return
    try:
        import requests

        requests.get(url, timeout=5)
        _logger.debug("Signal de vie envoyé à la veille externe.")
    except Exception as exc:  # noqa: BLE001 - jamais bloquant.
        _logger.debug("Signal de vie non transmis (%s).", exc)


def _purge_metrics(app):
    """Supprime les métriques plus anciennes que la rétention configurée."""
    retention_days = app.config.get("METRICS_RETENTION_DAYS", 90)
    cutoff = utcnow() - timedelta(days=retention_days)
    deleted = (
        db.session.query(Metric)
        .filter(Metric.ts < cutoff)
        .delete(synchronize_session=False)
    )
    db.session.commit()
    if deleted:
        _logger.info("Purge des métriques : %s lignes supprimées (< %s jours).", deleted, retention_days)


def run_once(app):
    """Exécute un cycle complet (commandes perdues + alertes + pointeuses + purges) — utile pour les tests."""
    with app.app_context():
        expire_lost_commands()
        evaluate_all(app)
        expire_leases(utcnow())
        refresh_waiting(utcnow())
        _purge_metrics(app)
        purge_tentatives(utcnow())
