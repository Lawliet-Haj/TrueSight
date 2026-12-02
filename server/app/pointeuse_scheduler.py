"""Choix du PC qui lit une pointeuse, et remise des tâches au battement.

À chaque battement, le serveur décide si le PC est le meilleur candidat pour
lire une pointeuse de son emplacement, réserve la pointeuse pour lui (UPDATE
conditionnel, identique sur SQLite et PostgreSQL) et renvoie la tâche.
"""
from __future__ import annotations

import ipaddress
import uuid
from datetime import datetime, timedelta, timezone

from flask import current_app
from sqlalchemy import update

from .extensions import db
from .models import Agent, Pointeuse, PointeusePc, PointeuseTentative
from .pointeuse_crypto import SecretKeyMissing, decrypt_secret
from .releases import parse_version

ONLINE_SECONDS = 90
LEASE_SECONDS = 240
MIN_AGENT_VERSION = (1, 6, 0)


def aware(dt: datetime | None) -> datetime | None:
    """Rend un horodatage « aware » UTC (SQLite relit des dates naïves)."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def expire_leases(now: datetime) -> int:
    """Libère les réservations échues. Stub : la tâche 4 l'implémente."""
    return 0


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


def is_due(p: Pointeuse, now: datetime) -> bool:
    return bool(
        p.active
        and not p.blocked
        and p.lease_until is None
        and (p.test_requested or p.next_due_at is None or aware(p.next_due_at) <= now)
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
    """Tâches à remettre à ce PC (réservation prise pour chacune)."""
    expire_leases(now)
    if not current_app.config.get("POINTEUSES_ENABLED"):
        return []
    if agent.site_id is None:
        return []
    jobs: list[dict] = []
    pointeuses = db.session.query(Pointeuse).filter(Pointeuse.site_id == agent.site_id).all()
    for p in pointeuses:
        if not is_due(p, now):
            continue
        cands = candidates(p, now)
        if not cands or cands[0].id != agent.id:
            continue
        is_test = bool(p.test_requested)
        # Secrets lus AVANT la réservation : illisibles = on passe, rien n'est pris.
        try:
            comm_key = _comm_key(p)
            odoo_token = (
                decrypt_secret(p.odoo_token_enc)
                if (not is_test and p.odoo_token_enc) else None
            )
        except SecretKeyMissing:
            current_app.logger.warning(
                "pointeuse %s : secrets illisibles, tâche non remise", p.id)
            continue
        job_id = uuid.uuid4()
        until = now + timedelta(seconds=LEASE_SECONDS)
        res = db.session.execute(
            update(Pointeuse)
            .where(Pointeuse.id == p.id, Pointeuse.lease_until.is_(None))
            .values(lease_agent_id=agent.id, lease_until=until, lease_job_id=job_id,
                    waiting_since=None, test_requested=False)
        )
        if res.rowcount != 1:
            db.session.rollback()
            continue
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
            "deadline": _iso_z(until),
            "previous_fingerprint": p.fingerprint,
            "previous_record_count": p.record_count,
        }
        if not is_test:
            job["odoo_url"] = p.odoo_url
            job["odoo_token"] = odoo_token
        jobs.append(job)
    return jobs
