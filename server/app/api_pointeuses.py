"""API JSON des pointeuses ZKTeco (tableau de bord).

Lecture et actions courantes : administrateurs ; création, réglages, jeton,
suppression : super-administrateur. Le jeton Odoo et la Comm Key ne sortent
jamais d'ici (ni réponse, ni message d'erreur, ni journal d'audit).
"""
import ipaddress

from flask import Blueprint, g, jsonify, request

from . import pointeuse_scheduler as sch
from .api_dashboard import _iso_utc, _parse_uuid
from .extensions import db
from .models import (
    Agent,
    Pointeuse,
    PointeusePc,
    PointeuseTentative,
    Site,
    utcnow,
)
from .pointeuse_alerts import clear_alert
from .pointeuse_crypto import encrypt_secret, secrets_available
from .security import admin_required, superadmin_required, write_audit

bp = Blueprint("api_pointeuses", __name__, url_prefix="/api/v1")

_NO_KEY = {"error": "POINTEUSES_KEY manquante"}
_NOT_FOUND = {"error": "pointeuse introuvable"}

# Champs de réglage entiers et leurs bornes.
_INT_RANGES = {
    "port": (1, 65535),
    "interval_min": (1, 60),
    "clock_threshold_s": (10, 3600),
    "alert_after_min": (15, 1440),
}
_BOOLS = ("set_clock", "active")


class _Invalid(Exception):
    pass


def _body():
    """Corps JSON (objet) ; ``None`` s'il est d'un autre type (liste, texte, nombre)."""
    data = request.get_json(silent=True)
    if data is None:
        return {}
    return data if isinstance(data, dict) else None


_BAD_BODY = {"error": "corps JSON (objet) attendu"}


def _get(pid):
    uid = _parse_uuid(pid)
    return db.session.get(Pointeuse, uid) if uid else None


def _num(v):
    """Numeric PostgreSQL = Decimal : toujours un nombre JSON."""
    if v is None:
        return None
    f = float(v)
    return int(f) if f.is_integer() else f


def _int_in(data, key, lo, hi):
    raw = data[key]
    if isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
        raise _Invalid(f"{key} invalide")
    if isinstance(raw, str):
        raw = raw.strip()
    try:
        n = int(raw)
    except (TypeError, ValueError):
        raise _Invalid(f"{key} invalide") from None
    if not lo <= n <= hi:
        raise _Invalid(f"{key} doit être entre {lo} et {hi}")
    return n


def _clean_str(v):
    return v.strip() if isinstance(v, str) else v


def _validate(data: dict, creating: bool) -> dict:
    """Valeurs nettoyées et validées (clés présentes seulement). Lève _Invalid."""
    out = {}
    if "name" in data or creating:
        name = _clean_str(data.get("name"))
        if not isinstance(name, str) or not name:
            raise _Invalid("nom requis")
        out["name"] = name[:120]
    if "site_id" in data or creating:
        sid = _parse_uuid(_clean_str(data.get("site_id")))
        if sid is None or db.session.get(Site, sid) is None:
            raise _Invalid("emplacement introuvable")
        out["site_id"] = sid
    if "ip" in data or creating:
        ip = _clean_str(data.get("ip"))
        try:
            if not isinstance(ip, str):
                raise ValueError
            ipaddress.IPv4Address(ip)
        except ValueError:
            raise _Invalid("adresse IP (IPv4) invalide") from None
        out["ip"] = ip
    if "odoo_url" in data:
        # Facultative (décision R8) : sans elle, la pointeuse peut être testée mais
        # jamais synchronisée. Vide = absente ; donnée, elle doit être en https://.
        url = _clean_str(data.get("odoo_url"))
        if url is None or url == "":
            out["odoo_url"] = None
        else:
            url = url.rstrip("/").strip() if isinstance(url, str) else ""
            if not url.startswith("https://") or len(url) <= len("https://"):
                raise _Invalid("adresse Odoo en https:// obligatoire")
            out["odoo_url"] = url
    for key, (lo, hi) in _INT_RANGES.items():
        if key in data and data[key] is not None:
            out[key] = _int_in(data, key, lo, hi)
    for key in _BOOLS:
        if key in data:
            if not isinstance(data[key], bool):
                raise _Invalid(f"{key} doit être vrai ou faux")
            out[key] = data[key]
    if "comm_key" in data:
        ck = data["comm_key"]
        if ck is None or (isinstance(ck, str) and not ck.strip()):
            out["comm_key"] = None
        else:
            out["comm_key"] = _int_in(data, "comm_key", 0, 999999)
    return out


def _clean_token(raw):
    tok = "".join(raw.split()) if isinstance(raw, str) else ""
    if not tok:
        raise _Invalid("jeton Odoo requis")
    return tok


def _optional_token(raw):
    """Jeton à la création : facultatif (décision R8) ; absent ou blanc = aucun."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if not isinstance(raw, str):
        raise _Invalid("jeton Odoo invalide")
    return _clean_token(raw)


def _summary(p: Pointeuse, site, holder, now) -> dict:
    return {
        "id": str(p.id),
        "name": p.name,
        "site": {"id": str(p.site_id), "name": site.name if site else None},
        "ip": p.ip,
        "port": p.port,
        "state": sch.state_of(p, now),
        "last_success_at": _iso_utc(p.last_success_at),
        "holder": ({"id": str(holder.id), "hostname": holder.hostname}
                   if holder else None),
        "last_clock_offset_s": p.last_clock_offset_s,
        "record_count": p.record_count,
        "record_capacity": p.record_capacity,
        # Ce que la pointeuse a dit d'elle-même (test de lecture ou synchro).
        "serial": p.serial,
        "device_name": p.device_name,
        "firmware": p.firmware,
        "user_count": p.user_count,
        "waiting_since": _iso_utc(p.waiting_since),
        "failing_since": _iso_utc(p.failing_since),
        "blocked_message": p.blocked_message,
        "has_comm_key": bool(p.comm_key_enc),
        "set_clock": p.set_clock,
        "active": p.active,
    }


def _tentative(t: PointeuseTentative, hosts: dict) -> dict:
    return {
        "id": str(t.id),
        "agent_id": str(t.agent_id) if t.agent_id else None,
        "hostname": hosts.get(t.agent_id),
        "kind": t.kind,
        "status": t.status,
        "error_kind": t.error_kind,
        "message": t.message,
        "started_at": _iso_utc(t.started_at),
        "finished_at": _iso_utc(t.finished_at),
        "sent": t.sent,
        "created": t.created,
        "already": t.already,
        "anomalies": t.anomalies,
        "bad_clock": t.bad_clock,
        "clock_offset_s": t.clock_offset_s,
        "clock_set": t.clock_set,
        "full_resend": t.full_resend,
        "record_count": t.record_count,
        "duration_s": _num(t.duration_s),
    }


@bp.get("/pointeuses")
@admin_required
def list_pointeuses():
    now = utcnow()
    rows = db.session.query(Pointeuse).all()
    sites = {s.id: s for s in db.session.query(Site)}
    ids = {p.holder_agent_id for p in rows if p.holder_agent_id}
    holders = ({a.id: a for a in db.session.query(Agent).filter(Agent.id.in_(ids))}
               if ids else {})
    rows.sort(key=lambda p: (
        (sites[p.site_id].name or "").lower() if p.site_id in sites else "",
        p.name.lower()))
    return jsonify({"pointeuses": [
        _summary(p, sites.get(p.site_id), holders.get(p.holder_agent_id), now)
        for p in rows]})


@bp.get("/pointeuses/<pid>")
@admin_required
def get_pointeuse(pid):
    p = _get(pid)
    if p is None:
        return jsonify(_NOT_FOUND), 404
    now = utcnow()
    site = db.session.get(Site, p.site_id)
    holder = db.session.get(Agent, p.holder_agent_id) if p.holder_agent_id else None
    out = _summary(p, site, holder, now)
    out.update({
        "odoo_url": p.odoo_url,
        "interval_min": p.interval_min,
        "clock_threshold_s": p.clock_threshold_s,
        "alert_after_min": p.alert_after_min,
        "has_token": bool(p.odoo_token_enc),
    })
    states = {s.agent_id: s for s in db.session.query(PointeusePc)
              .filter(PointeusePc.pointeuse_id == p.id)}
    cands = []
    for a in sch.candidates(p, now):
        s = states.get(a.id)
        cands.append({
            "id": str(a.id),
            "hostname": a.hostname,
            "role": "titulaire" if a.id == p.holder_agent_id else "candidat",
            "pause_until": _iso_utc(s.pause_until) if s else None,
            "last_ok_at": _iso_utc(s.last_ok_at) if s else None,
            "last_fail_kind": s.last_fail_kind if s else None,
        })
    # PC qui seraient candidats sans une pause en cours (candidates() les exclut
    # exactement pour cela : l'ordonnanceur en dépend, on ne le change pas).
    cand_ids = {a.id for a in sch.candidates(p, now)}
    paused = []
    for a in sch._online_agents(p, now):
        s = states.get(a.id)
        if (a.id in cand_ids or s is None or s.pause_until is None
                or sch.aware(s.pause_until) <= now or not sch._on_network(a, p.ip)):
            continue
        paused.append((sch.aware(s.pause_until), a, s))
    for _, a, s in sorted(paused, key=lambda t: t[0]):
        cands.append({
            "id": str(a.id),
            "hostname": a.hostname,
            "role": "en_pause",
            "pause_until": _iso_utc(s.pause_until),
            "last_ok_at": _iso_utc(s.last_ok_at),
            "last_fail_kind": s.last_fail_kind,
        })
    out["candidates"] = cands
    out["off_network_online"] = [a.hostname for a in sch.off_network_online(p, now)]
    tents = (db.session.query(PointeuseTentative)
             .filter(PointeuseTentative.pointeuse_id == p.id)
             .order_by(PointeuseTentative.started_at.desc())
             .limit(50).all())
    agent_ids = {t.agent_id for t in tents if t.agent_id}
    hosts = ({a.id: a.hostname for a in
              db.session.query(Agent).filter(Agent.id.in_(agent_ids))}
             if agent_ids else {})
    out["tentatives"] = [_tentative(t, hosts) for t in tents]
    # Dernier « Tester la lecture » (même au-delà des 50 dernières tentatives).
    last_test = (db.session.query(PointeuseTentative)
                 .filter(PointeuseTentative.pointeuse_id == p.id,
                         PointeuseTentative.kind == "test")
                 .order_by(PointeuseTentative.started_at.desc())
                 .first())
    if last_test is not None and last_test.agent_id and last_test.agent_id not in hosts:
        a = db.session.get(Agent, last_test.agent_id)
        hosts[last_test.agent_id] = a.hostname if a else None
    out["last_test"] = (None if last_test is None else {
        "status": last_test.status,
        "error_kind": last_test.error_kind,
        "message": last_test.message,
        "started_at": _iso_utc(last_test.started_at),
        "finished_at": _iso_utc(last_test.finished_at),
        "hostname": hosts.get(last_test.agent_id),
    })
    return jsonify(out)


@bp.post("/pointeuses")
@superadmin_required
def create_pointeuse():
    data = _body()
    if data is None:
        return jsonify(_BAD_BODY), 400
    if not secrets_available():
        return jsonify(_NO_KEY), 503
    try:
        vals = _validate(data, creating=True)
        token = _optional_token(data.get("odoo_token"))
    except _Invalid as e:
        return jsonify({"error": str(e)}), 400
    comm_key = vals.pop("comm_key", None)
    # Jeton et adresse Odoo facultatifs (décision R8) : sans eux, la pointeuse se
    # teste (« Tester la lecture ») mais ne se synchronise jamais.
    p = Pointeuse(**vals,
                  odoo_token_enc=encrypt_secret(token) if token is not None else None,
                  comm_key_enc=(encrypt_secret(str(comm_key))
                                if comm_key is not None else None),
                  next_due_at=utcnow())
    db.session.add(p)
    db.session.flush()
    write_audit(action="pointeuse.create", user_id=g.user.id,
                details={"pointeuse_id": str(p.id), "name": p.name}, commit=False)
    db.session.commit()
    return jsonify({"id": str(p.id), "has_token": bool(p.odoo_token_enc)}), 201


@bp.patch("/pointeuses/<pid>")
@superadmin_required
def update_pointeuse(pid):
    p = _get(pid)
    if p is None:
        return jsonify(_NOT_FOUND), 404
    data = _body()
    if data is None:
        return jsonify(_BAD_BODY), 400
    data.pop("odoo_token", None)  # le jeton ne change que par /token
    try:
        vals = _validate(data, creating=False)
    except _Invalid as e:
        return jsonify({"error": str(e)}), 400
    if vals.get("comm_key") is not None and not secrets_available():
        return jsonify(_NO_KEY), 503
    changed = []
    if "comm_key" in vals:
        ck = vals.pop("comm_key")
        # Chiffrement non déterministe : on signale le champ sans comparer.
        if ck is not None or p.comm_key_enc is not None:
            p.comm_key_enc = encrypt_secret(str(ck)) if ck is not None else None
            changed.append("comm_key")
    for k, v in vals.items():
        if getattr(p, k) != v:
            setattr(p, k, v)
            changed.append(k)
    if {"ip", "port", "comm_key"} & set(changed):
        # Réglage de connexion changé : les pauses venaient peut-être de lui (R10 a).
        db.session.flush()  # la pointeuse d'abord, l'état des PC ensuite
        sch.reset_pauses(p.id)
    write_audit(action="pointeuse.update", user_id=g.user.id,
                details={"pointeuse_id": str(p.id), "fields": changed}, commit=False)
    db.session.commit()
    return jsonify({"id": str(p.id), "changed": changed})


@bp.post("/pointeuses/<pid>/token")
@superadmin_required
def change_token(pid):
    p = _get(pid)
    if p is None:
        return jsonify(_NOT_FOUND), 404
    if not secrets_available():
        return jsonify(_NO_KEY), 503
    data = _body()
    if data is None:
        return jsonify(_BAD_BODY), 400
    try:
        token = _clean_token(data.get("odoo_token"))
    except _Invalid as e:
        return jsonify({"error": str(e)}), 400
    p.odoo_token_enc = encrypt_secret(token)
    write_audit(action="pointeuse.token", user_id=g.user.id,
                details={"pointeuse_id": str(p.id), "message": "jeton changé"},
                commit=False)
    db.session.commit()
    return jsonify({"ok": True})


@bp.delete("/pointeuses/<pid>")
@superadmin_required
def delete_pointeuse(pid):
    p = _get(pid)
    if p is None:
        return jsonify(_NOT_FOUND), 404
    pid_, name = p.id, p.name
    # Même ordre de verrous que les comptes rendus (tentatives, puis pointeuse) :
    # suppression explicite plutôt que par la cascade, sans interblocage PostgreSQL.
    db.session.query(PointeuseTentative).filter(
        PointeuseTentative.pointeuse_id == pid_).delete(synchronize_session=False)
    db.session.query(PointeusePc).filter(
        PointeusePc.pointeuse_id == pid_).delete(synchronize_session=False)
    db.session.query(Pointeuse).filter(Pointeuse.id == pid_).delete(
        synchronize_session=False)
    db.session.expire_all()
    write_audit(action="pointeuse.delete", user_id=g.user.id,
                details={"pointeuse_id": str(pid_), "name": name}, commit=False)
    db.session.commit()
    return jsonify({"ok": True})


def _action(pid, audit_action, apply):
    p = _get(pid)
    if p is None:
        return jsonify(_NOT_FOUND), 404
    apply(p)
    write_audit(action=audit_action, user_id=g.user.id,
                details={"pointeuse_id": str(p.id), "name": p.name}, commit=False)
    db.session.commit()
    return jsonify({"ok": True})


@bp.post("/pointeuses/<pid>/sync-now")
@admin_required
def sync_now(pid):
    def apply(p):
        p.next_due_at = utcnow()
        db.session.flush()
        sch.reset_pauses(p.id)  # R10 a : tous les PC peuvent reprendre la main
    return _action(pid, "pointeuse.sync_now", apply)


@bp.post("/pointeuses/<pid>/test")
@admin_required
def test_now(pid):
    def apply(p):
        p.test_requested = True
    return _action(pid, "pointeuse.test", apply)


@bp.post("/pointeuses/<pid>/unblock")
@admin_required
def unblock(pid):
    def apply(p):
        p.blocked = False
        p.blocked_message = None
        p.next_due_at = utcnow()
        clear_alert(p, "reglage")
        db.session.flush()
        sch.reset_pauses(p.id)  # R10 a
    return _action(pid, "pointeuse.unblock", apply)
