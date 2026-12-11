"""Choix du PC qui lit une pointeuse, remise des tâches, comptes rendus et bascule.

À chaque battement, le serveur décide si le PC est le meilleur candidat pour
lire une pointeuse de son emplacement, réserve la pointeuse pour lui (UPDATE
conditionnel, identique sur SQLite et PostgreSQL) et renvoie la tâche.

Le PC rend ensuite un compte rendu (``handle_report``) ; sans compte rendu à la
fin de la réservation, la boucle de fond (``expire_leases``) la libère. Un échec
met le PC en pause pour cette pointeuse : le candidat suivant la prend à son
battement (« on passe au suivant »).

Ordre des verrous, le même partout pour éviter tout interblocage PostgreSQL :
la tentative d'abord, la pointeuse ensuite, l'état du PC en dernier.
"""
from __future__ import annotations

import ipaddress
import uuid
from datetime import datetime, timedelta, timezone

from flask import current_app
from sqlalchemy import update

from .extensions import db
from .models import Agent, Pointeuse, PointeusePc, PointeuseTentative
from .pointeuse_alerts import clear_alert, raise_alert
from .pointeuse_crypto import SecretKeyMissing, decrypt_secret
from .releases import parse_version

ONLINE_SECONDS = 90
LEASE_SECONDS = 240
MIN_AGENT_VERSION = (1, 6, 0)

# Pause d'un PC pour une pointeuse après un échec, selon sa nature (secondes).
PAUSES = {"pointeuse_injoignable": 900, "odoo_injoignable": 300,
          "pointeuse_erreur": 300, "no_report": 900}
# 3 « pointeuse_injoignable » d'affilée sans aucune réussite : PC hors réseau, 24 h.
OFF_NETWORK_AFTER = 3
OFF_NETWORK_PAUSE = 86400
# Deux échecs séparés de plus de 30 min : la période d'échec repart de zéro.
FAILURE_GAP_SECONDS = 1800
MEMORY_ALERT_RATIO = 0.90
# Erreurs de réglage : pointeuse bloquée jusqu'à « Remettre en route ».
BLOCKING_KINDS = {"pointeuse_refuse", "odoo_refuse"}
TENTATIVES_RETENTION_DAYS = 30
# « À jour » : synchro réussie depuis moins d'un intervalle + une réservation + 60 s
# (décision R9). Au-delà, « en retard », sans alerte.
UP_TO_DATE_GRACE_SECONDS = 60

# Natures d'échec qu'un PC peut rendre ; toute autre valeur vaut pointeuse_erreur
# (``no_report`` est réservé au serveur).
_REPORTED_KINDS = {"pointeuse_injoignable", "odoo_injoignable", "pointeuse_erreur"} | BLOCKING_KINDS
_MESSAGE_MAX = 1000
_TEXT_MAX = 200
_INT_MIN, _INT_MAX = -(2 ** 31), 2 ** 31 - 1  # colonnes INTEGER de PostgreSQL

_GONE = {"error": "tâche introuvable"}
_CLOSED = {"error": "tâche close ou confiée à un autre PC"}


def aware(dt: datetime | None) -> datetime | None:
    """Rend un horodatage « aware » UTC (SQLite relit des dates naïves)."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


# --- Lecture défensive du compte rendu ---------------------------------------
# Un compte rendu mal formé ne doit jamais provoquer une erreur 500 : toute
# valeur illisible devient None.
def _int(v) -> int | None:
    if isinstance(v, bool):
        return None
    try:
        if isinstance(v, int):
            n = v
        elif isinstance(v, float):
            n = int(v)  # ValueError (NaN) / OverflowError (inf)
        elif isinstance(v, str):
            n = int(v.strip())
        else:
            return None
    except (ValueError, OverflowError):
        return None
    return n if _INT_MIN <= n <= _INT_MAX else None


def _float(v) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        if isinstance(v, (int, float)):
            x = float(v)
        elif isinstance(v, str):
            x = float(v.strip())
        else:
            return None
    except (ValueError, OverflowError):
        return None
    return x if abs(x) < 1e9 else None  # NaN et infinis échouent à la comparaison


def _text(v, limit: int) -> str | None:
    """Chaîne nettoyée, bornée : un « surrogate » isolé (JSON valide, mais pas
    encodable en UTF-8 par le pilote de la base) devient « ? » ; le caractère
    NUL, refusé par PostgreSQL, est retiré."""
    if not isinstance(v, str):
        return None
    v = v.encode("utf-8", "replace").decode("utf-8")
    return v.replace("\x00", "").strip()[:limit] or None


def _flag(v) -> bool | None:
    return v if isinstance(v, bool) else None


def _error_kind(v) -> str:
    return v if isinstance(v, str) and v in _REPORTED_KINDS else "pointeuse_erreur"


def _pc_state(pointeuse_id: uuid.UUID, agent_id: uuid.UUID) -> PointeusePc:
    s = db.session.get(PointeusePc, (pointeuse_id, agent_id))
    if s is None:
        s = PointeusePc(pointeuse_id=pointeuse_id, agent_id=agent_id,
                        consecutive_unreachable=0)
        db.session.add(s)
    return s


def _copy_device(p: Pointeuse, body: dict) -> None:
    """Champs lus sur la pointeuse elle-même."""
    p.serial = _text(body.get("serial"), _TEXT_MAX)
    p.device_name = _text(body.get("device_name"), _TEXT_MAX)
    p.firmware = _text(body.get("firmware"), _TEXT_MAX)
    p.record_count = _int(body.get("record_count"))
    p.record_capacity = _int(body.get("record_capacity"))
    p.user_count = _int(body.get("user_count"))


def _keep_progress(p: Pointeuse, body: dict) -> None:
    """Synchro en échec qui a quand même envoyé des pointages (décision R6) : on garde
    l'empreinte et le nombre de pointages lus. Sinon la tâche suivante redemande un
    renvoi complet depuis la date de reprise, et un renvoi plus long qu'une réservation
    ne finit jamais. Rien d'autre ne change (ni titulaire, ni succès, ni alertes)."""
    sent = _int(body.get("sent"))
    if sent is not None and sent > 0:
        p.fingerprint = _text(body.get("fingerprint"), _TEXT_MAX)
        p.record_count = _int(body.get("record_count"))


def _on_success(p: Pointeuse, agent_id: uuid.UUID, body: dict, now: datetime) -> None:
    s = _pc_state(p.id, agent_id)
    s.last_ok_at = now
    s.consecutive_unreachable = 0
    s.pause_until = None
    p.holder_agent_id = agent_id
    p.last_success_at = now
    p.next_due_at = now + timedelta(minutes=p.interval_min)
    p.failing_since = None
    p.last_failure_at = None
    _copy_device(p, body)
    p.fingerprint = _text(body.get("fingerprint"), _TEXT_MAX)
    p.last_clock_offset_s = _int(body.get("clock_offset_s"))
    clear_alert(p, "echec")
    count, cap = p.record_count, p.record_capacity
    if cap is not None and cap > 0 and count is not None and count / cap >= MEMORY_ALERT_RATIO:
        raise_alert(p, "memoire", round(100 * count / cap, 1),
                    round(100 * MEMORY_ALERT_RATIO, 1), now=now)
    else:
        clear_alert(p, "memoire")


def _on_test_failure(p: Pointeuse, agent_id: uuid.UUID | None, kind: str,
                     now: datetime) -> None:
    """Test de lecture raté (décision R10 b) : on note seulement le dernier échec du PC.

    Ni pause, ni compteur « hors réseau », ni période d'échec, ni blocage, ni alerte,
    ni prochaine synchro déplacée : le résultat se lit sur la page (tentatives)."""
    if agent_id is not None:
        s = _pc_state(p.id, agent_id)
        s.last_fail_at = now
        s.last_fail_kind = kind


def _on_failure(p: Pointeuse, agent_id: uuid.UUID | None, kind: str,
                message: str | None, now: datetime) -> None:
    """Échec d'une tentative (compte rendu en erreur, ou aucun compte rendu)."""
    if agent_id is not None:
        s = _pc_state(p.id, agent_id)
        s.last_fail_at = now
        s.last_fail_kind = kind
        if kind not in BLOCKING_KINDS:  # erreur de réglage : le PC n'y est pour rien
            pause = PAUSES[kind]
            if kind == "pointeuse_injoignable":
                s.consecutive_unreachable += 1
                if s.consecutive_unreachable >= OFF_NETWORK_AFTER and s.last_ok_at is None:
                    pause = OFF_NETWORK_PAUSE
            s.pause_until = now + timedelta(seconds=pause)
    if kind in BLOCKING_KINDS:
        p.blocked = True
        p.blocked_message = message
        raise_alert(p, "reglage", kind, None, now=now)
    p.next_due_at = now
    last = aware(p.last_failure_at)
    if (p.failing_since is None or last is None
            or (now - last).total_seconds() > FAILURE_GAP_SECONDS):
        p.failing_since = now
    p.last_failure_at = now
    failing_for = now - aware(p.failing_since)
    if failing_for >= timedelta(minutes=p.alert_after_min):
        raise_alert(p, "echec", int(failing_for.total_seconds() // 60),
                    p.alert_after_min, now=now)


def handle_report(agent: Agent, job_id: uuid.UUID, body: dict,
                  now: datetime) -> tuple[dict, int]:
    """Compte rendu d'une tâche par le PC qui l'a reçue.

    404 : tâche ou pointeuse inconnue ; 409 : tâche d'un autre PC ou déjà close
    (rejeu, compte rendu tardif après la reprise par un autre PC). Dans ces cas,
    rien n'est modifié.
    """
    t = db.session.get(PointeuseTentative, job_id)
    if t is None:
        return dict(_GONE), 404
    if t.agent_id != agent.id:
        return dict(_CLOSED), 409
    p = db.session.get(Pointeuse, t.pointeuse_id)
    if p is None:  # pointeuse supprimée (la cascade n'est pas forcée sous SQLite)
        return dict(_GONE), 404
    is_test = t.kind == "test"
    ok = body.get("ok") is True
    kind = None if ok else _error_kind(body.get("error_kind"))
    message = _text(body.get("message"), _MESSAGE_MAX)

    # Clôture conditionnelle (encore « running ») : face à expire_leases ou à un
    # rejeu, un seul gagnant.
    closed = db.session.execute(
        update(PointeuseTentative)
        .where(PointeuseTentative.id == job_id,
               PointeuseTentative.status == "running")
        .values(status="ok" if ok else "error", error_kind=kind, message=message,
                finished_at=now,
                sent=_int(body.get("sent")), created=_int(body.get("created")),
                already=_int(body.get("already")), anomalies=_int(body.get("anomalies")),
                bad_clock=_int(body.get("bad_clock")),
                clock_offset_s=_int(body.get("clock_offset_s")),
                clock_set=_flag(body.get("clock_set")),
                full_resend=_flag(body.get("full_resend")),
                record_count=_int(body.get("record_count")),
                duration_s=_float(body.get("duration_s")))
    ).rowcount
    # Ne libère que SA réservation, jamais celle d'un autre PC.
    released = db.session.execute(
        update(Pointeuse)
        .where(Pointeuse.id == p.id, Pointeuse.lease_job_id == job_id)
        .values(lease_agent_id=None, lease_until=None, lease_job_id=None)
    ).rowcount
    if closed != 1 or released != 1:
        db.session.rollback()
        return dict(_CLOSED), 409

    if ok and is_test:
        _copy_device(p, body)  # ni titulaire, ni prochaine synchro
    elif ok:
        _on_success(p, agent.id, body, now)
    elif is_test:
        _on_test_failure(p, agent.id, kind, now)
    else:
        _keep_progress(p, body)
        _on_failure(p, agent.id, kind, message, now)
    db.session.commit()
    return {"ok": True}, 200


def expire_leases(now: datetime) -> int:
    """Libère les réservations dépassées ; renvoie leur nombre.

    Tentative encore en cours = aucun compte rendu : ``no_report``, pause du PC,
    échec enregistré, pointeuse due tout de suite. Valide ses écritures (le
    battement peut annuler sa transaction ensuite).
    """
    expired = (
        db.session.query(Pointeuse.id, Pointeuse.lease_job_id, Pointeuse.lease_agent_id)
        .filter(Pointeuse.lease_until.isnot(None), Pointeuse.lease_until < now)
        .all()
    )
    count = 0
    for pid, job_id, agent_id in expired:
        kind = (db.session.query(PointeuseTentative.kind)
                .filter(PointeuseTentative.id == job_id).scalar())
        closed = db.session.execute(
            update(PointeuseTentative)
            .where(PointeuseTentative.id == job_id, PointeuseTentative.status == "running")
            .values(status="no_report", error_kind="no_report", finished_at=now)
        ).rowcount
        count += db.session.execute(
            update(Pointeuse)
            .where(Pointeuse.id == pid, Pointeuse.lease_job_id == job_id)
            .values(lease_agent_id=None, lease_until=None, lease_job_id=None)
        ).rowcount
        if closed == 1:  # sinon un compte rendu l'a déjà close : rien à reprocher au PC
            p = db.session.get(Pointeuse, pid)
            if kind == "test":  # un test sans compte rendu n'aggrave rien (R10 b)
                _on_test_failure(p, agent_id, "no_report", now)
            else:
                _on_failure(p, agent_id, "no_report", None, now)
        db.session.commit()
    return count


def refresh_waiting(now: datetime) -> None:
    """« En attente d'un PC » : posé pour une pointeuse due sans candidat, effacé sinon.

    Jamais d'alerte : le PC n'est qu'un transport, la pointeuse garde tout.
    """
    for p in db.session.query(Pointeuse).all():
        waiting = is_due(p, now) and not candidates(p, now)
        if waiting and p.waiting_since is None:
            p.waiting_since = now
        elif not waiting and p.waiting_since is not None:
            p.waiting_since = None
    db.session.commit()


def state_of(p: Pointeuse, now: datetime) -> str:
    """État affiché, dans cet ordre : inactive, bloquee, echec, attente, puis a_jour
    seulement si la dernière synchro réussie est récente (décision R9), sinon
    en_retard (jamais synchronisée, clé de chiffrement absente, interrupteur coupé,
    planificateur en panne…). « En retard » n'alerte jamais : personne n'a échoué."""
    if not p.active:
        return "inactive"
    if p.blocked:
        return "bloquee"
    if p.failing_since is not None:
        return "echec"
    if p.waiting_since is not None:
        return "attente"
    last = aware(p.last_success_at)
    interval = p.interval_min if p.interval_min is not None else 5
    window = interval * 60 + LEASE_SECONDS + UP_TO_DATE_GRACE_SECONDS
    if last is not None and (now - last).total_seconds() <= window:
        return "a_jour"
    return "en_retard"


def reset_pauses(pointeuse_id: uuid.UUID) -> None:
    """Lève la pause et remet à zéro le compteur « hors réseau » de tous les PC de la
    pointeuse (décision R10 a) : réglage de connexion changé, « Synchroniser
    maintenant », « Remettre en route ». Pointeuse d'abord, état des PC ensuite."""
    db.session.execute(
        update(PointeusePc)
        .where(PointeusePc.pointeuse_id == pointeuse_id)
        .values(pause_until=None, consecutive_unreachable=0)
        .execution_options(synchronize_session=False)
    )


def purge_tentatives(now: datetime) -> int:
    """Supprime les tentatives de plus de 30 jours ; renvoie leur nombre."""
    cutoff = now - timedelta(days=TENTATIVES_RETENTION_DAYS)
    deleted = (
        db.session.query(PointeuseTentative)
        .filter(PointeuseTentative.started_at < cutoff)
        .delete(synchronize_session=False)
    )
    db.session.commit()
    return deleted


def _on_network(agent: Agent, ip: str | None) -> bool:
    """True si une IP locale de l'agent est sur le réseau contenant ``ip``."""
    if not ip:
        return False
    try:
        target = ipaddress.ip_address(ip.strip())
    except ValueError:
        return False
    for entry in agent.local_ipv4 or []:
        try:
            if target in ipaddress.ip_interface(entry).network:
                return True
        except ValueError:
            continue
    return False


def _online_agents(p: Pointeuse, now: datetime) -> list[Agent]:
    """Agents actifs du site, assez récents, en ligne."""
    since = now - timedelta(seconds=ONLINE_SECONDS)
    agents = (
        db.session.query(Agent)
        .filter(Agent.site_id == p.site_id, Agent.is_active.is_(True),
                Agent.last_seen_at >= since)
        .all()
    )
    out = []
    for a in agents:
        v = parse_version(a.agent_version)
        if v is None or v < MIN_AGENT_VERSION:
            continue
        out.append(a)
    return out


def candidates(p: Pointeuse, now: datetime) -> list[Agent]:
    """PC pouvant lire la pointeuse, du plus au moins indiqué."""
    states = {
        s.agent_id: s
        for s in db.session.query(PointeusePc).filter(PointeusePc.pointeuse_id == p.id)
    }
    out = []
    for a in _online_agents(p, now):
        if not _on_network(a, p.ip):
            continue
        s = states.get(a.id)
        if s is not None and s.pause_until is not None and aware(s.pause_until) > now:
            continue
        out.append(a)

    def key(a: Agent):
        s = states.get(a.id)
        last_ok = aware(s.last_ok_at) if s else None
        return (
            a.id != p.holder_agent_id,
            last_ok is None,
            -(last_ok.timestamp() if last_ok else 0),
            (a.hostname or "").lower(),
        )

    return sorted(out, key=key)


def off_network_online(p: Pointeuse, now: datetime) -> list[Agent]:
    """PC du site en ligne dont aucune IP n'est sur le réseau de la pointeuse."""
    return [a for a in _online_agents(p, now) if not _on_network(a, p.ip)]


def _can_sync(p: Pointeuse) -> bool:
    """Une synchro demande un jeton ET une adresse Odoo (décision R8)."""
    return bool(p.odoo_token_enc and p.odoo_url)


def is_due(p: Pointeuse, now: datetime) -> bool:
    """Tâche à remettre (décision R8). Un test demandé passe avant tout, même sur une
    pointeuse inactive, bloquée ou sans jeton : il sert justement à la vérifier avant
    la mise en service. Seule une réservation en cours l'attend."""
    if p.lease_until is not None:
        return False
    if p.test_requested:
        return True
    return bool(
        p.active
        and not p.blocked
        and _can_sync(p)
        and (p.next_due_at is None or aware(p.next_due_at) <= now)
    )


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _comm_key(p: Pointeuse) -> int:
    """Comm Key en clair (0 si absente ou non numérique). Peut lever SecretKeyMissing."""
    if not p.comm_key_enc:
        return 0
    try:
        return int(decrypt_secret(p.comm_key_enc))
    except (ValueError, TypeError):
        return 0


def jobs_for_agent(agent: Agent, now: datetime) -> list[dict]:
    """Tâches à remettre à ce PC (réservation prise pour chacune).

    Chaque pointeuse est traitée à part : une erreur sur l'une est annulée et
    journalisée, et les tâches déjà réservées et validées pour les autres sont
    rendues quand même (sinon le PC ne les recevrait jamais et leur réservation
    finirait en « sans compte rendu »)."""
    expire_leases(now)
    if not current_app.config.get("POINTEUSES_ENABLED"):
        return []
    if agent.site_id is None:
        return []
    jobs: list[dict] = []
    ids = [pid for (pid,) in (
        db.session.query(Pointeuse.id)
        .filter(Pointeuse.site_id == agent.site_id)
        .order_by(Pointeuse.name, Pointeuse.id).all())]
    for pid in ids:
        try:
            job = _claim(agent, db.session.get(Pointeuse, pid), now)
        except Exception:  # noqa: BLE001 - une pointeuse ne doit pas priver les autres
            db.session.rollback()
            current_app.logger.exception(
                "pointeuse %s : remise de la tâche impossible", pid)
            continue
        if job is not None:
            jobs.append(job)
    return jobs


def _claim(agent: Agent, p: Pointeuse | None, now: datetime) -> dict | None:
    """Réserve la pointeuse pour ce PC s'il en est le premier candidat ; rend la tâche."""
    if p is None or not is_due(p, now):
        return None
    is_test = bool(p.test_requested)
    if not is_test and not _can_sync(p):
        return None  # jamais de synchro sans jeton ni adresse Odoo (R8)
    cands = candidates(p, now)
    if not cands or cands[0].id != agent.id:
        return None
    # Adresse et jeton lus UNE fois, avant la réservation : la tâche porte ces valeurs
    # et l'UPDATE ci-dessous vérifie qu'elles sont toujours posées.
    odoo_url = p.odoo_url
    token_enc = p.odoo_token_enc
    # Secrets lus AVANT la réservation : illisibles = on passe, rien n'est pris.
    try:
        comm_key = _comm_key(p)
        odoo_token = None if is_test else decrypt_secret(token_enc)
    except SecretKeyMissing:
        current_app.logger.warning(
            "pointeuse %s : secrets illisibles, tâche non remise", p.id)
        return None
    job_id = uuid.uuid4()
    until = now + timedelta(seconds=LEASE_SECONDS)
    conditions = [Pointeuse.id == p.id, Pointeuse.lease_until.is_(None)]
    if not is_test:
        # Une synchro ne se réserve que si l'adresse et le jeton sont encore posés
        # (un réglage retiré entre le contrôle et la réservation ne laisse rien).
        conditions += [Pointeuse.odoo_url.is_not(None),
                       Pointeuse.odoo_token_enc.is_not(None)]
    res = db.session.execute(
        update(Pointeuse)
        .where(*conditions)
        .values(lease_agent_id=agent.id, lease_until=until, lease_job_id=job_id,
                waiting_since=None, test_requested=False)
    )
    if res.rowcount != 1:
        db.session.rollback()
        return None
    kind = "test" if is_test else "sync"
    db.session.add(PointeuseTentative(
        id=job_id, pointeuse_id=p.id, agent_id=agent.id, kind=kind,
        status="running", started_at=now,
    ))
    db.session.commit()
    job = {
        "job_id": str(job_id),
        "kind": kind,
        "pointeuse_id": str(p.id),
        "name": p.name,
        "ip": p.ip,
        "port": p.port,
        "comm_key": comm_key,
        "set_clock": bool(p.set_clock),
        "clock_threshold_s": p.clock_threshold_s,
        # Décision R11 : l'agent borne la tâche avec sa propre horloge monotone à
        # partir de cette durée ; « deadline » reste là pour information.
        "expires_in_s": int((until - now).total_seconds()),
        "deadline": _iso_z(until),
        "previous_fingerprint": p.fingerprint,
        "previous_record_count": p.record_count,
    }
    if not is_test:
        job["odoo_url"] = odoo_url
        job["odoo_token"] = odoo_token
    return job
