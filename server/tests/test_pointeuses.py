"""Tests des pointeuses : secrets chiffrés, tables, suppression d'un emplacement."""
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app  # noqa: E402
from app.config import TestConfig  # noqa: E402
from app.extensions import db  # noqa: E402


@pytest.fixture()
def app():
    application = create_app(TestConfig)
    yield application
    with application.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture(autouse=True)
def _reset_enroll_rate_limit():
    from app import api_agent, web

    api_agent._enroll_hits.clear()
    web._login_failures.clear()
    yield


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def admin_session(client, app):
    resp = client.post(
        "/login",
        data={"email": TestConfig.ADMIN_EMAIL, "password": TestConfig.ADMIN_PASSWORD},
        follow_redirects=False,
    )
    assert resp.status_code in (302, 303)
    return client


def _enroll(client, machine_id="MACHINE-TEST-001"):
    resp = client.post(
        "/api/v1/enroll",
        json={
            "enrollment_token": TestConfig.ENROLLMENT_TOKEN,
            "machine_id": machine_id,
            "hostname": "PC-TEST-01",
            "os_version": "Windows 11 Pro 26100",
            "agent_version": "1.0.0",
        },
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()
    return data["agent_id"], data["agent_token"]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_secret_roundtrip(app):
    with app.app_context():
        from app.pointeuse_crypto import decrypt_secret, encrypt_secret

        enc = encrypt_secret("jeton-odoo-123")
        assert "jeton-odoo-123" not in enc
        assert decrypt_secret(enc) == "jeton-odoo-123"


def test_secret_key_missing(app):
    app.config["POINTEUSES_KEY"] = ""
    with app.app_context():
        from app.pointeuse_crypto import (
            SecretKeyMissing,
            encrypt_secret,
            secrets_available,
        )

        assert secrets_available() is False
        with pytest.raises(SecretKeyMissing):
            encrypt_secret("x")


def test_tables_and_defaults(app):
    with app.app_context():
        from app.models import Agent, Pointeuse, PointeusePc, PointeuseTentative, Site

        site = Site(name="Tana")
        db.session.add(site)
        db.session.flush()
        p = Pointeuse(name="Entrée", site_id=site.id)
        db.session.add(p)
        db.session.flush()
        assert p.port == 4370 and p.interval_min == 5
        assert p.set_clock is False and p.active is True and p.blocked is False
        assert p.clock_threshold_s == 60 and p.alert_after_min == 60
        a = Agent(machine_id="M1", hostname="PC", token_hash="x",
                  local_ipv4=["10.0.0.5/24"])
        db.session.add(a)
        db.session.flush()
        db.session.add(PointeusePc(pointeuse_id=p.id, agent_id=a.id))
        db.session.add(PointeuseTentative(pointeuse_id=p.id, agent_id=a.id,
                                          kind="sync", status="running"))
        db.session.commit()
        assert db.session.get(Agent, a.id).local_ipv4 == ["10.0.0.5/24"]


def test_site_with_pointeuse_cannot_be_deleted(admin_session, app):
    with app.app_context():
        from app.models import Pointeuse, Site

        site = Site(name="Tana")
        db.session.add(site)
        db.session.flush()
        db.session.add(Pointeuse(name="Entrée", site_id=site.id))
        db.session.commit()
        sid = str(site.id)
    resp = admin_session.delete(f"/api/v1/sites/{sid}")
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "des pointeuses utilisent cet emplacement"
    with app.app_context():
        from app.models import Site
        import uuid

        assert db.session.get(Site, uuid.UUID(sid)) is not None


def test_heartbeat_stores_local_ipv4(client, app):
    import uuid
    from app.models import Agent

    aid, tok = _enroll(client)
    resp = client.post(f"/api/v1/agents/{aid}/heartbeat", headers=_auth(tok),
                       json={"metrics": {}, "local_ipv4": ["10.216.1.129/24", "pas-une-ip", "fe80::1/64"]})
    assert resp.status_code == 200
    with app.app_context():
        assert db.session.get(Agent, uuid.UUID(aid)).local_ipv4 == ["10.216.1.129/24"]


def test_heartbeat_without_local_ipv4_keeps_previous(client, app):
    import uuid
    from app.models import Agent

    aid, tok = _enroll(client)
    client.post(f"/api/v1/agents/{aid}/heartbeat", headers=_auth(tok),
                json={"metrics": {}, "local_ipv4": ["10.0.0.5/24"]})
    client.post(f"/api/v1/agents/{aid}/heartbeat", headers=_auth(tok), json={"metrics": {}})
    with app.app_context():
        assert db.session.get(Agent, uuid.UUID(aid)).local_ipv4 == ["10.0.0.5/24"]


def test_heartbeat_local_ipv4_capped_at_16(client, app):
    import uuid
    from app.models import Agent

    aid, tok = _enroll(client)
    ips = [f"10.0.0.{i}/24" for i in range(1, 30)]
    client.post(f"/api/v1/agents/{aid}/heartbeat", headers=_auth(tok),
                json={"metrics": {}, "local_ipv4": ips})
    with app.app_context():
        assert db.session.get(Agent, uuid.UUID(aid)).local_ipv4 == ips[:16]


def test_agent_detail_exposes_local_ipv4(admin_session, client):
    aid, tok = _enroll(client)
    client.post(f"/api/v1/agents/{aid}/heartbeat", headers=_auth(tok),
                json={"metrics": {}, "local_ipv4": ["192.168.1.20/24"]})
    resp = admin_session.get(f"/api/v1/agents/{aid}")
    assert resp.status_code == 200
    assert resp.get_json()["local_ipv4"] == ["192.168.1.20/24"]


# --- Tâche 3 : choix du PC et remise des tâches --------------------------
def _site(name="Tana"):
    from app.models import Site

    s = Site(name=name)
    db.session.add(s)
    db.session.commit()
    return s.id


def _pointeuse(app, site, ip="10.216.1.21", **kw):
    from app.models import Pointeuse
    from app.pointeuse_crypto import encrypt_secret

    with app.app_context():
        p = Pointeuse(name="Entrée", site_id=site, ip=ip,
                      odoo_url="https://odoo.example.com",
                      odoo_token_enc=encrypt_secret("jeton-odoo-123"), **kw)
        db.session.add(p)
        db.session.commit()
        return p.id


def _agent_online(client, app, site, ipv4, version="1.6.0", hostname="PC"):
    resp = client.post("/api/v1/enroll", json={
        "enrollment_token": TestConfig.ENROLLMENT_TOKEN,
        "machine_id": "M-" + hostname, "hostname": hostname,
        "os_version": "Windows 11", "agent_version": version})
    data = resp.get_json()
    from app.models import Agent
    import uuid as _u

    with app.app_context():
        a = db.session.get(Agent, _u.UUID(data["agent_id"]))
        a.site_id = site
        db.session.commit()
    _hb(client, data["agent_id"], data["agent_token"], ipv4, version, hostname)
    return data["agent_id"], data["agent_token"]


def _hb(client, aid, token, ipv4, version="1.6.0", hostname="PC"):
    r = client.post(f"/api/v1/agents/{aid}/heartbeat", headers=_auth(token),
                    json={"local_ipv4": ipv4, "agent_version": version,
                          "hostname": hostname, "metrics": {}})
    assert r.status_code == 200
    return r.get_json()


@pytest.fixture()
def two_pcs(client, app):
    with app.app_context():
        site = _site()
    pcs = {}
    for n in ("A-PC", "B-PC"):
        pcs[n] = _agent_online(client, app, site, ["10.216.1.30/24"], hostname=n)
    pid = _pointeuse(app, site)  # après les agents : aucun battement ne l'a prise

    def hb(name):
        aid, tok = pcs[name]
        return _hb(client, aid, tok, ["10.216.1.30/24"], hostname=name)

    return site, pid, hb


def test_job_given_to_first_candidate_only(client, app, two_pcs):
    _, pid, hb = two_pcs
    # B-PC d'abord : il n'est pas premier candidat, donc rien, bien que due.
    assert "pointeuse_jobs" not in hb("B-PC")
    assert [j["pointeuse_id"] for j in hb("A-PC")["pointeuse_jobs"]] == [str(pid)]


def test_job_payload_has_token_and_deadline(client, app, two_pcs):
    job = two_pcs[2]("A-PC")["pointeuse_jobs"][0]
    assert job["odoo_token"] == "jeton-odoo-123" and job["kind"] == "sync"
    assert job["deadline"].endswith("Z") and job["comm_key"] == 0


def test_candidates_filters(client, app):
    from datetime import timedelta
    from app.models import Agent, Pointeuse, PointeusePc, utcnow
    from app.pointeuse_scheduler import candidates
    import uuid as _u

    with app.app_context():
        site, other = _site(), _site("Autre")
    ok = _agent_online(client, app, site, ["10.216.1.5/24"], hostname="OK-PC")
    _agent_online(client, app, other, ["10.216.1.6/24"], hostname="AUTRE")
    _agent_online(client, app, site, ["10.216.1.7/24"], version="1.5.14", hostname="OLD")
    stale = _agent_online(client, app, site, ["10.216.1.8/24"], hostname="STALE")
    _agent_online(client, app, site, ["192.168.1.10/24"], hostname="OFFNET")
    paused = _agent_online(client, app, site, ["10.216.1.9/24"], hostname="PAUSED")
    pid = _pointeuse(app, site)
    with app.app_context():
        now = utcnow()
        db.session.get(Agent, _u.UUID(stale[0])).last_seen_at = now - timedelta(seconds=120)
        db.session.add(PointeusePc(pointeuse_id=pid, agent_id=_u.UUID(paused[0]),
                                   pause_until=now + timedelta(minutes=5)))
        db.session.commit()
        p = db.session.get(Pointeuse, pid)
        assert [a.hostname for a in candidates(p, now)] == ["OK-PC"]


def test_holder_first_then_previous_successes(client, app):
    from datetime import timedelta
    from app.models import Pointeuse, PointeusePc, utcnow
    from app.pointeuse_scheduler import candidates
    import uuid as _u

    with app.app_context():
        site = _site()
    ids = {n: _agent_online(client, app, site, ["10.216.1.5/24"], hostname=n)[0]
           for n in ("A", "B", "C", "D")}
    pid = _pointeuse(app, site)
    with app.app_context():
        now = utcnow()
        p = db.session.get(Pointeuse, pid)
        p.holder_agent_id = _u.UUID(ids["D"])
        db.session.add(PointeusePc(pointeuse_id=pid, agent_id=_u.UUID(ids["C"]),
                                   last_ok_at=now - timedelta(hours=1)))
        db.session.add(PointeusePc(pointeuse_id=pid, agent_id=_u.UUID(ids["B"]),
                                   last_ok_at=now - timedelta(hours=2)))
        db.session.commit()
        assert [a.hostname for a in candidates(p, now)] == ["D", "C", "B", "A"]


def test_lease_taken_once(client, app, two_pcs):
    from app.models import Agent, utcnow
    from app.pointeuse_scheduler import jobs_for_agent
    import uuid as _u

    _, pid, hb = two_pcs
    assert hb("A-PC")["pointeuse_jobs"]
    with app.app_context():
        a = db.session.query(Agent).filter_by(hostname="A-PC").one()
        assert jobs_for_agent(a, utcnow()) == []


def test_switch_off_gives_no_job(client, app, two_pcs):
    app.config["POINTEUSES_ENABLED"] = False
    assert "pointeuse_jobs" not in two_pcs[2]("A-PC")


def test_test_request_gives_test_job_without_token(client, app, two_pcs):
    from app.models import Pointeuse
    from app.pointeuse_crypto import encrypt_secret

    _, pid, hb = two_pcs
    with app.app_context():
        p = db.session.get(Pointeuse, pid)
        p.test_requested = True
        p.next_due_at = None
        p.comm_key_enc = encrypt_secret("123")
        db.session.commit()
    job = hb("A-PC")["pointeuse_jobs"][0]
    assert job["kind"] == "test" and "odoo_token" not in job and "odoo_url" not in job
    assert job["comm_key"] == 123
    with app.app_context():
        assert db.session.get(Pointeuse, pid).test_requested is False


def test_lease_claim_rowcount_guard(client, app, two_pcs, monkeypatch):
    from app import pointeuse_scheduler as sch
    from app.models import Agent, PointeuseTentative, utcnow

    hb = two_pcs[2]
    assert hb("A-PC")["pointeuse_jobs"]
    monkeypatch.setattr(sch, "is_due", lambda p, now: True)
    with app.app_context():
        a = db.session.query(Agent).filter_by(hostname="A-PC").one()
        assert sch.jobs_for_agent(a, utcnow()) == []
        assert db.session.query(PointeuseTentative).count() == 1


def test_unreadable_secret_gives_no_claim(client, app, two_pcs):
    from app.models import Pointeuse, PointeuseTentative

    _, pid, hb = two_pcs
    with app.app_context():
        db.session.get(Pointeuse, pid).odoo_token_enc = "illisible"
        db.session.commit()
    assert "pointeuse_jobs" not in hb("A-PC")
    with app.app_context():
        assert db.session.get(Pointeuse, pid).lease_until is None
        assert db.session.query(PointeuseTentative).count() == 0


def test_scheduler_failure_keeps_heartbeat_ok(client, app, two_pcs, monkeypatch):
    from app import api_agent

    def boom(agent, now):
        raise RuntimeError("panne")

    monkeypatch.setattr(api_agent, "jobs_for_agent", boom)
    assert "pointeuse_jobs" not in two_pcs[2]("A-PC")


# --- Tâche 4 : comptes rendus, bascule et alertes -------------------------
class _Clock:
    """Heure du serveur pilotée par le test (battements et comptes rendus)."""

    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, **kw):
        from datetime import timedelta

        self.t = self.t + timedelta(**kw)
        return self.t


@pytest.fixture()
def clock(monkeypatch):
    from app import api_agent
    from app.models import utcnow

    c = _Clock(utcnow().replace(microsecond=0))
    monkeypatch.setattr(api_agent, "utcnow", c)
    return c


@pytest.fixture()
def n8n(monkeypatch):
    """Notifications n8n reçues (type, nom, agent_id, valeur, seuil)."""
    from app import alerts

    calls = []

    def fake(app, alert_type, hostname, agent_id, value, threshold):
        calls.append((alert_type, hostname, agent_id, value, threshold))
        return True

    monkeypatch.setattr(alerts, "_notify_n8n", fake)
    return calls


class _Duo:
    """Deux PC (A-PC, B-PC) sur le réseau d'une pointeuse « Entrée »."""

    def __init__(self, client, pid, pcs):
        self.client, self.pid, self.pcs = client, pid, pcs

    def aid(self, name):
        import uuid as _u

        return _u.UUID(self.pcs[name][0])

    def hb(self, name):
        aid, tok = self.pcs[name]
        return _hb(self.client, aid, tok, ["10.216.1.30/24"], hostname=name)

    def job(self, name):
        jobs = self.hb(name).get("pointeuse_jobs") or []
        return jobs[0] if jobs else None

    def report(self, name, job_id, body=None, raw=None):
        aid, tok = self.pcs[name]
        url = f"/api/v1/agents/{aid}/pointeuse-jobs/{job_id}"
        if raw is not None:
            return self.client.post(url, headers=_auth(tok), data=raw,
                                    content_type="application/json")
        return self.client.post(url, headers=_auth(tok), json=body)

    # Lectures : à appeler dans un app_context.
    def p(self):
        from app.models import Pointeuse

        return db.session.get(Pointeuse, self.pid)

    def pc(self, name):
        from app.models import PointeusePc

        return db.session.get(PointeusePc, (self.pid, self.aid(name)))

    def tentative(self, job_id):
        import uuid as _u
        from app.models import PointeuseTentative

        return db.session.get(PointeuseTentative, _u.UUID(str(job_id)))


@pytest.fixture()
def duo(client, app, clock):
    with app.app_context():
        site = _site()
    pcs = {n: _agent_online(client, app, site, ["10.216.1.30/24"], hostname=n)
           for n in ("A-PC", "B-PC")}
    pid = _pointeuse(app, site)
    return _Duo(client, pid, pcs)


OK_REPORT = {
    "ok": True, "error_kind": None, "message": None,
    "serial": "CJDE2023", "device_name": "X628-C", "firmware": "Ver 6.60",
    "record_count": 70525, "record_capacity": 100000, "user_count": 42,
    "fingerprint": "ab" * 32, "full_resend": False, "sent": 12, "created": 10,
    "already": 2, "anomalies": 0, "bad_clock": 0, "clock_offset_s": -3,
    "clock_set": False, "duration_s": 4.5,
}


def _err(kind, message="échec"):
    return {"ok": False, "error_kind": kind, "message": message}


def test_success_sets_holder_and_next_due(app, duo, clock):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware

    job = duo.job("A-PC")
    t = clock.advance(seconds=20)
    r = duo.report("A-PC", job["job_id"], OK_REPORT)
    assert r.status_code == 200 and r.get_json() == {"ok": True}
    with app.app_context():
        p = duo.p()
        assert p.holder_agent_id == duo.aid("A-PC")
        assert aware(p.next_due_at) == t + timedelta(minutes=5)
        assert aware(p.last_success_at) == t
        assert p.lease_until is None and p.lease_job_id is None and p.lease_agent_id is None
        assert (p.serial, p.device_name, p.firmware) == ("CJDE2023", "X628-C", "Ver 6.60")
        assert (p.record_count, p.record_capacity, p.user_count) == (70525, 100000, 42)
        assert p.fingerprint == "ab" * 32 and p.last_clock_offset_s == -3
        assert aware(duo.pc("A-PC").last_ok_at) == t
        tt = duo.tentative(job["job_id"])
        assert tt.status == "ok" and tt.error_kind is None and aware(tt.finished_at) == t
        assert (tt.sent, tt.created, tt.already, tt.anomalies, tt.bad_clock) == (12, 10, 2, 0, 0)
        assert (tt.clock_offset_s, tt.clock_set, tt.full_resend) == (-3, False, False)
        assert tt.record_count == 70525 and float(tt.duration_s) == 4.5
    clock.advance(minutes=1)
    assert duo.job("A-PC") is None  # pas due avant l'intervalle


def test_test_job_success_copies_device_fields_only(app, duo, clock):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware

    due = clock() + timedelta(hours=1)
    with app.app_context():
        p = duo.p()
        p.test_requested = True
        p.next_due_at = due
        db.session.commit()
    job = duo.job("A-PC")
    assert job["kind"] == "test"
    r = duo.report("A-PC", job["job_id"], {
        "ok": True, "serial": "S1", "device_name": "X628-C", "firmware": "Ver 6.60",
        "record_count": 70525, "record_capacity": 100000, "user_count": 42,
        "fingerprint": "ff" * 32, "clock_offset_s": 7})
    assert r.status_code == 200
    with app.app_context():
        p = duo.p()
        assert (p.serial, p.device_name, p.firmware) == ("S1", "X628-C", "Ver 6.60")
        assert (p.record_count, p.record_capacity, p.user_count) == (70525, 100000, 42)
        assert p.holder_agent_id is None and p.last_success_at is None
        assert aware(p.next_due_at) == due
        assert p.fingerprint is None and p.last_clock_offset_s is None
        assert p.lease_until is None
        assert duo.pc("A-PC") is None
        assert duo.tentative(job["job_id"]).status == "ok"


def test_unreachable_pauses_pc_and_next_takes_over(app, duo, clock):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware

    job = duo.job("A-PC")
    t = clock.advance(seconds=15)
    assert duo.report("A-PC", job["job_id"], _err("pointeuse_injoignable")).status_code == 200
    with app.app_context():
        s = duo.pc("A-PC")
        assert aware(s.pause_until) == t + timedelta(minutes=15)
        assert s.consecutive_unreachable == 1
        assert s.last_fail_kind == "pointeuse_injoignable" and aware(s.last_fail_at) == t
        p = duo.p()
        assert aware(p.next_due_at) == t
        assert p.lease_until is None and p.lease_job_id is None and p.holder_agent_id is None
        tt = duo.tentative(job["job_id"])
        assert (tt.status, tt.error_kind, tt.message) == ("error", "pointeuse_injoignable", "échec")
        assert aware(tt.finished_at) == t
    clock.advance(seconds=10)
    assert duo.job("A-PC") is None  # en pause : sinon premier candidat (ordre des noms)
    nxt = duo.job("B-PC")
    assert nxt is not None and nxt["job_id"] != job["job_id"]


@pytest.mark.parametrize("kind", ["odoo_injoignable", "pointeuse_erreur"])
def test_transient_errors_pause_five_minutes(app, duo, clock, kind):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware

    job = duo.job("A-PC")
    t = clock()
    duo.report("A-PC", job["job_id"], _err(kind))
    with app.app_context():
        s = duo.pc("A-PC")
        assert aware(s.pause_until) == t + timedelta(minutes=5)
        assert s.consecutive_unreachable == 0 and s.last_fail_kind == kind


# Décision R6 : un échec de synchro qui a envoyé des pointages garde l'empreinte et le
# nombre de pointages, sinon chaque tâche suivante reprend le renvoi complet depuis la
# date de reprise et n'en voit jamais la fin.
_PROGRESSION = {"fingerprint": "cd" * 32, "record_count": 70525, "serial": "AUTRE",
                "device_name": "Autre", "firmware": "Ver 9", "record_capacity": 1,
                "user_count": 1, "clock_offset_s": 99}


def _avec_empreinte(app, duo):
    with app.app_context():
        p = duo.p()
        p.fingerprint, p.record_count = "00" * 32, 70000
        db.session.commit()


def test_failed_sync_with_progress_keeps_fingerprint_and_count(app, duo, clock):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware

    _avec_empreinte(app, duo)
    job = duo.job("A-PC")
    assert job["previous_fingerprint"] == "00" * 32
    t = clock.advance(seconds=200)
    body = {**_err("pointeuse_erreur", "Délai de la tâche dépassé"), **_PROGRESSION, "sent": 1500}
    assert duo.report("A-PC", job["job_id"], body).status_code == 200
    with app.app_context():
        p = duo.p()
        assert p.fingerprint == "cd" * 32 and p.record_count == 70525
        # Rien d'autre : ni appareil, ni titulaire, ni succès, ni écart d'horloge.
        assert (p.serial, p.device_name, p.firmware) == (None, None, None)
        assert (p.record_capacity, p.user_count, p.last_clock_offset_s) == (None, None, None)
        assert p.holder_agent_id is None and p.last_success_at is None
        # Toutes les règles d'un échec s'appliquent toujours.
        assert aware(p.next_due_at) == t and p.lease_until is None
        assert aware(p.failing_since) == t and aware(p.last_failure_at) == t
        s = duo.pc("A-PC")
        assert aware(s.pause_until) == t + timedelta(minutes=5) and s.last_ok_at is None
        assert s.last_fail_kind == "pointeuse_erreur"
        tt = duo.tentative(job["job_id"])
        assert (tt.status, tt.sent) == ("error", 1500)
    # La tâche suivante part de la nouvelle empreinte : Odoo reprend à son last_seq.
    clock.advance(seconds=10)
    nxt = duo.job("B-PC")
    assert nxt["previous_fingerprint"] == "cd" * 32 and nxt["previous_record_count"] == 70525


@pytest.mark.parametrize("sent", [0, None, "abc", -3, "absent"])
def test_failed_sync_without_progress_keeps_previous_fingerprint(app, duo, clock, sent):
    _avec_empreinte(app, duo)
    job = duo.job("A-PC")
    body = {**_err("odoo_injoignable"), **_PROGRESSION}
    if sent != "absent":
        body["sent"] = sent
    assert duo.report("A-PC", job["job_id"], body).status_code == 200
    with app.app_context():
        p = duo.p()
        assert p.fingerprint == "00" * 32 and p.record_count == 70000


def test_failed_test_job_never_stores_fingerprint(app, duo, clock):
    _avec_empreinte(app, duo)
    with app.app_context():
        duo.p().test_requested = True
        db.session.commit()
    job = duo.job("A-PC")
    assert job["kind"] == "test"
    body = {**_err("pointeuse_erreur"), **_PROGRESSION, "sent": 10}
    assert duo.report("A-PC", job["job_id"], body).status_code == 200
    with app.app_context():
        p = duo.p()
        assert p.fingerprint == "00" * 32 and p.record_count == 70000


def test_three_unreachable_without_success_is_off_network(app, duo, clock):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware

    pauses = []
    for _ in range(3):
        job = duo.job("A-PC")
        assert job is not None
        t = clock()
        duo.report("A-PC", job["job_id"], _err("pointeuse_injoignable"))
        with app.app_context():
            pauses.append(aware(duo.pc("A-PC").pause_until) - t)
        clock.advance(minutes=16)
    assert pauses == [timedelta(minutes=15), timedelta(minutes=15), timedelta(hours=24)]


def test_unreachable_after_a_success_stays_15_min(app, duo, clock):
    from datetime import timedelta
    from app.models import PointeusePc
    from app.pointeuse_scheduler import aware

    with app.app_context():
        db.session.add(PointeusePc(pointeuse_id=duo.pid, agent_id=duo.aid("A-PC"),
                                   last_ok_at=clock() - timedelta(days=1),
                                   consecutive_unreachable=2))
        db.session.commit()
    job = duo.job("A-PC")
    t = clock()
    duo.report("A-PC", job["job_id"], _err("pointeuse_injoignable"))
    with app.app_context():
        s = duo.pc("A-PC")
        assert s.consecutive_unreachable == 3
        assert aware(s.pause_until) == t + timedelta(minutes=15)


def test_no_report_expires_lease_and_next_takes_over(app, duo, clock):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware, expire_leases

    job = duo.job("A-PC")
    with app.app_context():
        until = aware(duo.p().lease_until)
        assert until == clock() + timedelta(seconds=240)
        assert expire_leases(until) == 0  # pas encore dépassée
        t = until + timedelta(seconds=1)
        assert expire_leases(t) == 1
    with app.app_context():  # nouvelle session : les écritures sont validées
        p = duo.p()
        assert p.lease_until is None and p.lease_job_id is None and p.lease_agent_id is None
        assert aware(p.next_due_at) == t
        assert aware(p.failing_since) == t and aware(p.last_failure_at) == t
        tt = duo.tentative(job["job_id"])
        assert (tt.status, tt.error_kind) == ("no_report", "no_report")
        assert aware(tt.finished_at) == t
        s = duo.pc("A-PC")
        assert aware(s.pause_until) == t + timedelta(minutes=15)
        assert s.last_fail_kind == "no_report" and s.consecutive_unreachable == 0
        assert expire_leases(t) == 0
    clock.t = t
    assert duo.job("A-PC") is None
    assert duo.job("B-PC") is not None


def test_expired_lease_of_closed_tentative_is_released_without_failure(app, duo, clock):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware, expire_leases

    job = duo.job("A-PC")
    with app.app_context():
        # Tentative déjà close (compte rendu gagnant) mais réservation encore là.
        duo.tentative(job["job_id"]).status = "ok"
        db.session.commit()
        t = aware(duo.p().lease_until) + timedelta(seconds=1)
        assert expire_leases(t) == 1
        p = duo.p()
        assert p.lease_until is None and p.lease_job_id is None
        assert p.failing_since is None
        assert duo.pc("A-PC") is None
        assert duo.tentative(job["job_id"]).status == "ok"


@pytest.mark.parametrize("kind", ["odoo_refuse", "pointeuse_refuse"])
def test_blocking_kind_blocks_and_alerts(app, duo, clock, n8n, kind):
    from app.pointeuse_scheduler import aware, state_of

    job = duo.job("A-PC")
    t = clock.advance(seconds=5)
    assert duo.report("A-PC", job["job_id"], _err(kind, "HTTP 401")).status_code == 200
    with app.app_context():
        p = duo.p()
        assert p.blocked is True and p.blocked_message == "HTTP 401"
        assert aware(p.alert_blocked_at) == t and state_of(p, t) == "bloquee"
        assert p.lease_until is None
        s = duo.pc("A-PC")
        assert s.pause_until is None and s.last_fail_kind == kind
    assert n8n == [("pointeuse_reglage", "Entrée", None, kind, None)]
    clock.advance(minutes=10)
    assert duo.job("A-PC") is None and duo.job("B-PC") is None
    assert len(n8n) == 1


def test_failure_alert_after_one_hour_of_real_attempts(app, duo, clock, n8n):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware

    t0 = clock()
    for k in range(5):  # t0, +15, +30, +45, +60 min
        clock.t = t0 + timedelta(minutes=15 * k)
        job = duo.job("A-PC")
        assert job is not None, k
        duo.report("A-PC", job["job_id"], _err("odoo_injoignable"))
        expected = [] if k < 4 else [("pointeuse_echec", "Entrée", None, 60, 60)]
        assert n8n == expected, k
    with app.app_context():
        p = duo.p()
        assert aware(p.failing_since) == t0
        assert aware(p.alert_failure_at) == t0 + timedelta(minutes=60)
    clock.advance(minutes=15)
    job = duo.job("A-PC")
    duo.report("A-PC", job["job_id"], _err("odoo_injoignable"))
    assert len(n8n) == 1  # une seule fois


def test_failure_period_restarts_after_30_min_gap(app, duo, clock, n8n):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware

    evening = (clock() + timedelta(days=1)).replace(hour=18, minute=0, second=0)
    morning = evening + timedelta(hours=14)  # le lendemain, 08:00
    for t in (evening, morning, morning + timedelta(minutes=30)):
        clock.t = t
        job = duo.job("A-PC")
        assert job is not None, t
        duo.report("A-PC", job["job_id"], _err("pointeuse_erreur"))
    with app.app_context():
        p = duo.p()
        # 14 h sans essai : la période repart ; 30 min tout juste : elle continue.
        assert aware(p.failing_since) == morning
        assert aware(p.last_failure_at) == morning + timedelta(minutes=30)
        assert p.alert_failure_at is None
    assert n8n == []


def test_success_clears_failure_alert(app, duo, clock):
    from datetime import timedelta
    from app.models import PointeusePc
    from app.pointeuse_scheduler import state_of

    job = duo.job("A-PC")
    with app.app_context():
        p = duo.p()
        p.failing_since = clock() - timedelta(hours=2)
        p.last_failure_at = clock() - timedelta(minutes=10)
        p.alert_failure_at = clock() - timedelta(hours=1)
        db.session.add(PointeusePc(pointeuse_id=duo.pid, agent_id=duo.aid("A-PC"),
                                   consecutive_unreachable=2,
                                   pause_until=clock() + timedelta(minutes=10)))
        db.session.commit()
    assert duo.report("A-PC", job["job_id"], OK_REPORT).status_code == 200
    with app.app_context():
        p = duo.p()
        assert p.alert_failure_at is None
        assert p.failing_since is None and p.last_failure_at is None
        s = duo.pc("A-PC")
        assert s.consecutive_unreachable == 0 and s.pause_until is None
        assert state_of(p, clock()) == "a_jour"


def test_memory_alert_at_90_percent(app, duo, clock, n8n):
    from app.pointeuse_scheduler import aware

    t = clock()
    job = duo.job("A-PC")
    duo.report("A-PC", job["job_id"], {**OK_REPORT, "record_count": 90000,
                                       "record_capacity": 100000})
    assert n8n == [("pointeuse_memoire", "Entrée", None, 90.0, 90.0)]
    with app.app_context():
        assert aware(duo.p().alert_memory_at) == t
    clock.advance(minutes=5)
    job = duo.job("A-PC")
    duo.report("A-PC", job["job_id"], {**OK_REPORT, "record_count": 95000})
    assert len(n8n) == 1  # toujours pleine : pas de deuxième envoi
    clock.advance(minutes=5)
    job = duo.job("A-PC")
    duo.report("A-PC", job["job_id"], {**OK_REPORT, "record_count": 89999})
    with app.app_context():
        assert duo.p().alert_memory_at is None
    assert len(n8n) == 1



@pytest.mark.parametrize("count,cap", [(None, 100000), (90000, 0), (90000, None)])
def test_memory_check_tolerates_missing_numbers(app, duo, clock, n8n, count, cap):
    job = duo.job("A-PC")
    r = duo.report("A-PC", job["job_id"], {**OK_REPORT, "record_count": count,
                                           "record_capacity": cap})
    assert r.status_code == 200
    with app.app_context():
        assert duo.p().alert_memory_at is None
    assert n8n == []


def test_expired_lease_of_deleted_agent(app, duo, clock):
    from datetime import timedelta
    from app.models import PointeusePc
    from app.pointeuse_scheduler import aware, expire_leases

    job = duo.job("A-PC")
    with app.app_context():
        p = duo.p()
        p.lease_agent_id = None  # agent supprimé : ON DELETE SET NULL
        db.session.commit()
        t = aware(p.lease_until) + timedelta(seconds=1)
        assert expire_leases(t) == 1
        assert duo.tentative(job["job_id"]).status == "no_report"
        assert aware(duo.p().failing_since) == t
        assert db.session.query(PointeusePc).count() == 0


@pytest.mark.parametrize("field", ["failing_since", "last_failure_at"])
def test_failure_with_half_set_failure_period_restarts_it(app, duo, clock, field):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware

    job = duo.job("A-PC")
    with app.app_context():
        # Période d'échec à moitié renseignée (saisie à la main) : pas d'erreur 500.
        setattr(duo.p(), field, clock() - timedelta(minutes=5))
        db.session.commit()
    t = clock.advance(seconds=10)
    assert duo.report("A-PC", job["job_id"], _err("pointeuse_erreur")).status_code == 200
    with app.app_context():
        p = duo.p()
        assert aware(p.failing_since) == t and aware(p.last_failure_at) == t

def test_report_unknown_job_404_foreign_or_closed_409(app, duo, clock):
    import uuid as _u

    job = duo.job("A-PC")
    r = duo.report("A-PC", str(_u.uuid4()), OK_REPORT)
    assert r.status_code == 404 and r.get_json() == {"error": "tâche introuvable"}
    r = duo.report("A-PC", "pas-un-uuid", OK_REPORT)
    assert r.status_code == 404 and r.get_json() == {"error": "tâche introuvable"}
    # Tâche d'un autre PC : refusée, rien ne bouge.
    r = duo.report("B-PC", job["job_id"], OK_REPORT)
    assert r.status_code == 409 and "error" in r.get_json()
    # Corps qui n'est pas un objet JSON : 400, rien ne bouge.
    r = duo.report("A-PC", job["job_id"], raw="[1, 2]")
    assert r.status_code == 400 and "error" in r.get_json()
    with app.app_context():
        assert duo.tentative(job["job_id"]).status == "running"
        p = duo.p()
        assert p.lease_job_id == _u.UUID(job["job_id"]) and p.holder_agent_id is None
        assert duo.pc("B-PC") is None and duo.pc("A-PC") is None
    assert duo.report("A-PC", job["job_id"], OK_REPORT).status_code == 200
    # Rejeu (ou compte rendu après clôture) : 409, rien ne bouge.
    r = duo.report("A-PC", job["job_id"], _err("pointeuse_injoignable"))
    assert r.status_code == 409
    with app.app_context():
        tt = duo.tentative(job["job_id"])
        assert tt.status == "ok" and tt.error_kind is None
        s = duo.pc("A-PC")
        assert s.pause_until is None and s.consecutive_unreachable == 0
        assert duo.p().failing_since is None


def test_report_after_pointeuse_deleted_404(app, duo, clock):
    from app.models import PointeusePc

    job = duo.job("A-PC")
    with app.app_context():
        db.session.delete(duo.p())
        db.session.commit()
        # SQLite ne force pas la cascade : la tentative reste, le garde est exercé.
        assert duo.tentative(job["job_id"]) is not None
    r = duo.report("A-PC", job["job_id"], OK_REPORT)
    assert r.status_code == 404 and r.get_json() == {"error": "tâche introuvable"}
    with app.app_context():
        assert duo.tentative(job["job_id"]).status == "running"
        assert db.session.query(PointeusePc).count() == 0


def _pointeuse_snapshot(p):
    return {c: getattr(p, c) for c in (
        "lease_agent_id", "lease_until", "lease_job_id", "holder_agent_id", "next_due_at",
        "last_success_at", "failing_since", "last_failure_at", "serial", "record_count",
        "blocked", "alert_failure_at", "alert_memory_at")}


def _pc_snapshot(s):
    return (s.pause_until, s.last_ok_at, s.consecutive_unreachable,
            s.last_fail_kind, s.last_fail_at)


def test_late_report_after_takeover_does_not_touch_new_lease(app, duo, clock):
    import uuid as _u

    j1 = duo.job("A-PC")
    clock.advance(seconds=241)
    assert duo.job("A-PC") is None  # réservation expirée à ce battement : A en pause
    j2 = duo.job("B-PC")
    assert j2 is not None
    with app.app_context():
        before_p = _pointeuse_snapshot(duo.p())
        before_a = _pc_snapshot(duo.pc("A-PC"))
        assert before_p["lease_job_id"] == _u.UUID(j2["job_id"])
    clock.advance(seconds=5)
    for body in (OK_REPORT, _err("pointeuse_injoignable")):
        assert duo.report("A-PC", j1["job_id"], body).status_code == 409
    with app.app_context():
        assert _pointeuse_snapshot(duo.p()) == before_p
        assert _pc_snapshot(duo.pc("A-PC")) == before_a
        assert duo.tentative(j1["job_id"]).status == "no_report"
        assert duo.tentative(j2["job_id"]).status == "running"
    assert duo.report("B-PC", j2["job_id"], OK_REPORT).status_code == 200
    with app.app_context():
        assert duo.p().holder_agent_id == duo.aid("B-PC")


def test_report_never_releases_another_jobs_lease(app, duo, clock):
    import uuid as _u

    j1 = duo.job("A-PC")
    clock.advance(seconds=241)
    duo.job("A-PC")
    j2 = duo.job("B-PC")
    with app.app_context():
        # État incohérent forcé : l'ancienne tentative se dit encore en cours.
        duo.tentative(j1["job_id"]).status = "running"
        db.session.commit()
        before_p = _pointeuse_snapshot(duo.p())
    assert duo.report("A-PC", j1["job_id"], OK_REPORT).status_code == 409
    with app.app_context():
        assert _pointeuse_snapshot(duo.p()) == before_p
        assert duo.p().lease_job_id == _u.UUID(j2["job_id"])
        assert duo.tentative(j1["job_id"]).status == "running"


def test_report_racing_expiry_answers_409(app, duo, clock):
    import uuid as _u
    from sqlalchemy import update
    from app.models import Agent, PointeuseTentative
    from app.pointeuse_scheduler import handle_report

    job = duo.job("A-PC")
    jid = _u.UUID(job["job_id"])
    with app.app_context():
        agent = db.session.get(Agent, duo.aid("A-PC"))
        db.session.get(PointeuseTentative, jid)  # lue « running »…
        # … puis close par la boucle de fond avant l'écriture du compte rendu.
        db.session.execute(
            update(PointeuseTentative).where(PointeuseTentative.id == jid)
            .values(status="no_report").execution_options(synchronize_session=False))
        _, code = handle_report(agent, jid, dict(OK_REPORT), clock())
        assert code == 409
        db.session.commit()  # une validation ultérieure n'écrit rien
    with app.app_context():
        p = duo.p()
        assert p.holder_agent_id is None and p.lease_job_id == jid
        assert duo.pc("A-PC") is None


def test_malformed_report_is_coerced_not_500(app, duo, clock):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware

    job = duo.job("A-PC")
    t = clock()
    raw = ('{"ok": "true", "error_kind": {"x": 1}, "message": ["liste"], "sent": "abc", '
           '"record_count": 99999999999, "duration_s": NaN, "clock_set": "oui", '
           '"anomalies": true, "inconnu": 1}')
    r = duo.report("A-PC", job["job_id"], raw=raw)
    assert r.status_code == 200
    with app.app_context():
        tt = duo.tentative(job["job_id"])
        assert tt.status == "error" and tt.error_kind == "pointeuse_erreur"
        assert tt.message is None and tt.sent is None and tt.record_count is None
        assert tt.duration_s is None and tt.clock_set is None and tt.anomalies is None
        assert aware(duo.pc("A-PC").pause_until) == t + timedelta(minutes=5)



def test_float_coercion_rejects_non_finite():
    # SQLite range NaN en NULL ; PostgreSQL le garderait dans duration_s (numeric).
    from app.pointeuse_scheduler import _float

    assert _float(float("nan")) is None and _float(float("inf")) is None
    assert _float(1e12) is None and _float(True) is None
    assert _float("4.5") == 4.5 and _float(3) == 3.0 and _float("abc") is None

def test_unknown_error_kind_counts_as_pointeuse_erreur(app, duo, clock):
    job = duo.job("A-PC")
    duo.report("A-PC", job["job_id"], _err("no_report"))  # nature réservée au serveur
    with app.app_context():
        assert duo.tentative(job["job_id"]).error_kind == "pointeuse_erreur"
        assert duo.pc("A-PC").consecutive_unreachable == 0


def test_success_report_numbers_and_text_cleaned(app, duo, clock):
    job = duo.job("A-PC")
    duo.report("A-PC", job["job_id"], {
        **OK_REPORT, "sent": 3.0, "record_count": "70525", "record_capacity": True,
        "serial": "  CJDE\u00002023  ", "message": "x" * 5000})
    with app.app_context():
        p = duo.p()
        assert p.record_count == 70525 and p.record_capacity is None
        assert p.serial == "CJDE2023"
        tt = duo.tentative(job["job_id"])
        assert tt.sent == 3 and len(tt.message) == 1000



def test_report_with_lone_surrogates_is_cleaned(app, duo, clock):
    # JSON valide, mais un « surrogate » isolé n'est pas encodable en UTF-8.
    job = duo.job("A-PC")
    raw = (r'{"ok": true, "serial": "CJDE\udcff2023", "device_name": "X\ud800", '
           r'"firmware": "\udcff", "message": "x\ud800y", "fingerprint": "ab\udcff"}')
    assert raw.isascii()  # les échappements arrivent tels quels au serveur
    r = duo.report("A-PC", job["job_id"], raw=raw)
    assert r.status_code == 200
    with app.app_context():
        p = duo.p()
        assert (p.serial, p.device_name, p.firmware) == ("CJDE?2023", "X?", "?")
        assert p.fingerprint == "ab?"
        assert duo.tentative(job["job_id"]).message == "x?y"

def test_raise_alert_once_and_clear(app, n8n):
    from datetime import timedelta
    from app.models import Pointeuse, utcnow
    from app.pointeuse_alerts import clear_alert, raise_alert
    from app.pointeuse_scheduler import aware

    with app.app_context():
        p = Pointeuse(name="Sortie", site_id=_site())
        db.session.add(p)
        db.session.commit()
        t = utcnow()
        raise_alert(p, "memoire", 91.0, 90.0, now=t)
        raise_alert(p, "memoire", 92.0, 90.0, now=t + timedelta(minutes=1))
        assert aware(p.alert_memory_at) == t
        assert n8n == []  # rien avant la validation
        db.session.commit()
        assert n8n == [("pointeuse_memoire", "Sortie", None, 91.0, 90.0)]
        clear_alert(p, "memoire")
        assert p.alert_memory_at is None
        raise_alert(p, "memoire", 93.0, 90.0)
        assert p.alert_memory_at is not None
        db.session.commit()
    assert n8n == [("pointeuse_memoire", "Sortie", None, 91.0, 90.0),
                   ("pointeuse_memoire", "Sortie", None, 93.0, 90.0)]


def test_rolled_back_alert_is_never_sent(app, n8n):
    from app.models import Pointeuse
    from app.pointeuse_alerts import raise_alert

    with app.app_context():
        p = Pointeuse(name="Sortie", site_id=_site())
        db.session.add(p)
        db.session.commit()
        raise_alert(p, "memoire", 95.0, 90.0)
        db.session.rollback()
        assert p.alert_memory_at is None
        db.session.commit()  # une validation ultérieure n'envoie rien non plus
    assert n8n == []


def test_alert_sent_after_commit_outside_transaction(app, duo, clock, monkeypatch):
    from datetime import timedelta
    from app import alerts
    from app.pointeuse_scheduler import aware, expire_leases

    seen = []

    def fake(app_, alert_type, hostname, agent_id, value, threshold):
        # Transaction close : verrous et connexion déjà rendus.
        seen.append((alert_type, db.session().in_transaction()))
        return True

    monkeypatch.setattr(alerts, "_notify_n8n", fake)
    # Compte rendu (requête) : alerte « réglage ».
    job = duo.job("A-PC")
    assert duo.report("A-PC", job["job_id"], _err("odoo_refuse", "HTTP 401")).status_code == 200
    assert seen == [("pointeuse_reglage", False)]
    # Expiration (battement, boucle de fond) : alerte « échec ».
    with app.app_context():
        p = duo.p()
        p.blocked = False
        p.failing_since = clock() - timedelta(hours=2)
        p.last_failure_at = clock() - timedelta(minutes=1)
        db.session.commit()
    job = duo.job("A-PC") or duo.job("B-PC")
    with app.app_context():
        t = aware(duo.p().lease_until) + timedelta(seconds=1)
        assert expire_leases(t) == 1
    assert seen[1:] == [("pointeuse_echec", False)]


def test_n8n_failure_after_commit_keeps_report_ok(app, duo, clock, monkeypatch):
    from app import alerts

    def boom(*args):
        raise RuntimeError("n8n en panne")

    monkeypatch.setattr(alerts, "_notify_n8n", boom)
    job = duo.job("A-PC")
    r = duo.report("A-PC", job["job_id"], _err("odoo_refuse", "HTTP 401"))
    assert r.status_code == 200
    with app.app_context():
        p = duo.p()
        assert p.blocked is True and p.alert_blocked_at is not None


def test_waiting_since_set_without_candidate_and_no_alert(app, n8n):
    from datetime import timedelta
    from app.models import Pointeuse, utcnow
    from app.pointeuse_scheduler import aware, expire_leases, refresh_waiting, state_of

    with app.app_context():
        site = _site()
    pid = _pointeuse(app, site)
    t0 = utcnow()
    later = t0 + timedelta(days=3)
    with app.app_context():
        refresh_waiting(t0)
    with app.app_context():  # nouvelle session : l'écriture est validée
        assert aware(db.session.get(Pointeuse, pid).waiting_since) == t0
        expire_leases(later)
        refresh_waiting(later)
        p = db.session.get(Pointeuse, pid)
        assert aware(p.waiting_since) == t0  # le début de l'attente est gardé
        assert state_of(p, later) == "attente"
        # Plus due (synchro faite ailleurs) : l'attente s'efface.
        p.next_due_at = later + timedelta(minutes=5)
        db.session.commit()
        refresh_waiting(later)
    with app.app_context():
        assert db.session.get(Pointeuse, pid).waiting_since is None
    assert n8n == []


def test_due_pointeuse_with_candidate_is_not_waiting(app):
    from app.models import Agent, Pointeuse, utcnow
    from app.pointeuse_scheduler import refresh_waiting

    t0 = utcnow()
    with app.app_context():
        site = _site()
        db.session.add(Agent(machine_id="M-X", hostname="X", token_hash="x", site_id=site,
                             agent_version="1.6.0", local_ipv4=["10.216.1.30/24"],
                             last_seen_at=t0))
        db.session.commit()
    pid = _pointeuse(app, site)
    with app.app_context():
        refresh_waiting(t0)
        assert db.session.get(Pointeuse, pid).waiting_since is None


def test_state_of_priorities(app):
    from app.models import Pointeuse, utcnow
    from app.pointeuse_scheduler import state_of

    now = utcnow()

    def mk(active=True, blocked=False, **kw):
        return Pointeuse(name="x", active=active, blocked=blocked, **kw)

    both = {"failing_since": now, "waiting_since": now}
    assert state_of(mk(active=False, blocked=True, **both), now) == "inactive"
    assert state_of(mk(blocked=True, **both), now) == "bloquee"
    assert state_of(mk(**both), now) == "echec"
    assert state_of(mk(waiting_since=now), now) == "attente"
    # R9 : « à jour » demande une synchro réussie récente ; jamais synchronisée = en retard.
    assert state_of(mk(), now) == "en_retard"
    assert state_of(mk(last_success_at=now), now) == "a_jour"


def test_purge_tentatives_older_than_30_days(app):
    from datetime import timedelta
    from app.models import Pointeuse, PointeuseTentative, utcnow
    from app.pointeuse_scheduler import purge_tentatives

    now = utcnow()
    with app.app_context():
        p = Pointeuse(name="x", site_id=_site())
        db.session.add(p)
        db.session.flush()
        old = PointeuseTentative(pointeuse_id=p.id, status="ok",
                                 started_at=now - timedelta(days=31))
        recent = PointeuseTentative(pointeuse_id=p.id, status="ok",
                                    started_at=now - timedelta(days=29))
        db.session.add_all([old, recent])
        db.session.commit()
        recent_id = recent.id
        assert purge_tentatives(now) == 1
    with app.app_context():
        assert [t.id for t in db.session.query(PointeuseTentative).all()] == [recent_id]


def test_background_loop_runs_pointeuse_jobs(app, monkeypatch):
    from types import SimpleNamespace
    from app import tasks

    class _Stop(Exception):
        pass

    def stop(_seconds):
        raise _Stop

    calls = []
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: 1e7, sleep=stop))
    monkeypatch.setattr(tasks, "expire_lost_commands", lambda: None)
    monkeypatch.setattr(tasks, "evaluate_all", lambda app: None)
    monkeypatch.setattr(tasks, "_purge_metrics", lambda app: None)
    monkeypatch.setattr(tasks, "_ping_watchdog", lambda app: None)
    monkeypatch.setattr(tasks, "expire_leases", lambda now: calls.append("expire"))
    monkeypatch.setattr(tasks, "refresh_waiting", lambda now: calls.append("waiting"))
    monkeypatch.setattr(tasks, "purge_tentatives", lambda now: calls.append("purge"))
    with pytest.raises(_Stop):
        tasks._run_loop(app)
    assert calls == ["expire", "waiting", "purge"]

    # Une panne des pointeuses n'arrête pas la boucle.
    def boom(now):
        calls.append("boom")
        raise RuntimeError("panne")

    calls.clear()
    monkeypatch.setattr(tasks, "expire_leases", boom)
    with pytest.raises(_Stop):
        tasks._run_loop(app)
    assert calls == ["boom", "purge"]


# --------------------------------------------------------------------------
# Tâche 5 : API du tableau de bord
# --------------------------------------------------------------------------
def _mk_site(app, name="Tana"):
    from app.models import Site

    with app.app_context():
        s = Site(name=name)
        db.session.add(s)
        db.session.commit()
        return str(s.id)


def _role_session(app, admin_session, email, role):
    r = admin_session.post("/api/v1/users", json={"email": email, "name": "U", "role": role})
    assert r.status_code == 201, r.get_data(as_text=True)
    jeton = r.get_json()["invitation"]["lien"].rsplit("/", 1)[-1]
    app.test_client().post(f"/invitation/{jeton}",
                           data={"password": "motdepasse123", "confirm": "motdepasse123"})
    c = app.test_client()
    assert c.post("/login", data={"email": email, "password": "motdepasse123"}
                  ).status_code in (302, 303)
    return c


def _payload(site, **kw):
    d = {"name": "Entrée", "site_id": site, "ip": "10.216.1.21",
         "odoo_url": "https://x.odoo.com", "odoo_token": "SECRET-TOKEN-xyz"}
    d.update(kw)
    return d


def _audit_dump(app):
    import json

    from app.models import AuditLog

    with app.app_context():
        return json.dumps([(a.action, a.details) for a in db.session.query(AuditLog)],
                          default=str)


def test_viewer_cannot_list_admin_can(app, admin_session):
    site = _mk_site(app)
    admin_session.post("/api/v1/pointeuses", json=_payload(site))
    viewer = _role_session(app, admin_session, "v@medicofi.fr", "viewer")
    assert viewer.get("/api/v1/pointeuses").status_code == 403
    admin = _role_session(app, admin_session, "a@medicofi.fr", "admin")
    r = admin.get("/api/v1/pointeuses")
    assert r.status_code == 200
    rows = r.get_json()["pointeuses"]
    assert len(rows) == 1 and rows[0]["site"]["name"] == "Tana"
    # R9 : jamais synchronisée = « en retard » (et non plus « à jour »).
    assert rows[0]["state"] == "en_retard" and rows[0]["has_comm_key"] is False


def test_admin_cannot_create_superadmin_can(app, admin_session):
    site = _mk_site(app)
    admin = _role_session(app, admin_session, "a@medicofi.fr", "admin")
    assert admin.post("/api/v1/pointeuses", json=_payload(site)).status_code == 403
    r = admin_session.post("/api/v1/pointeuses", json=_payload(site, comm_key="123"))
    assert r.status_code == 201
    pid = r.get_json()["id"]
    assert admin.patch(f"/api/v1/pointeuses/{pid}", json={"name": "X"}).status_code == 403
    assert admin.post(f"/api/v1/pointeuses/{pid}/token",
                      json={"odoo_token": "t"}).status_code == 403
    assert admin.delete(f"/api/v1/pointeuses/{pid}").status_code == 403
    d = admin.get(f"/api/v1/pointeuses/{pid}").get_json()
    assert d["has_comm_key"] is True and d["has_token"] is True and d["tentatives"] == []


def test_create_cleans_pasted_values(app, admin_session):
    from app.models import Pointeuse
    from app.pointeuse_crypto import decrypt_secret
    import uuid as _u

    site = _mk_site(app)
    r = admin_session.post("/api/v1/pointeuses", json=_payload(
        site, name="  Entrée  ", ip=" 10.216.1.21 ", odoo_url=" https://x.odoo.com/ ",
        odoo_token=" abc\n def\r\n", comm_key=" 42 "))
    assert r.status_code == 201, r.get_data(as_text=True)
    with app.app_context():
        p = db.session.get(Pointeuse, _u.UUID(r.get_json()["id"]))
        assert (p.name, p.ip, p.odoo_url) == ("Entrée", "10.216.1.21", "https://x.odoo.com")
        assert decrypt_secret(p.odoo_token_enc) == "abcdef"
        assert decrypt_secret(p.comm_key_enc) == "42"


def test_create_refuses_http_url_and_bad_ip(app, admin_session):
    site = _mk_site(app)
    r = admin_session.post("/api/v1/pointeuses",
                           json=_payload(site, odoo_url="http://x.odoo.com"))
    assert r.status_code == 400 and "https://" in r.get_json()["error"]
    for bad in ("999.1.1.1", "10.0.0", "pointeuse.local", "", "::1"):
        assert admin_session.post("/api/v1/pointeuses",
                                  json=_payload(site, ip=bad)).status_code == 400, bad
    for k, v in (("port", 0), ("port", 70000), ("interval_min", 61), ("clock_threshold_s", 9),
                 ("alert_after_min", 14), ("comm_key", "abc"), ("comm_key", 1000000),
                 ("name", "  "), ("site_id", "nope"), ("set_clock", "oui")):
        assert admin_session.post("/api/v1/pointeuses",
                                  json=_payload(site, **{k: v})).status_code == 400, (k, v)
    from app.models import Pointeuse

    with app.app_context():
        assert db.session.query(Pointeuse).count() == 0


def test_token_never_in_responses_nor_audit(app, admin_session):
    site = _mk_site(app)
    secret, ck = "SECRET-TOKEN-xyz", "987654"
    seen = []
    r = admin_session.post("/api/v1/pointeuses", json=_payload(site, comm_key=ck))
    seen.append(r.get_data(as_text=True))
    pid = r.get_json()["id"]
    seen.append(admin_session.get("/api/v1/pointeuses").get_data(as_text=True))
    seen.append(admin_session.get(f"/api/v1/pointeuses/{pid}").get_data(as_text=True))
    seen.append(admin_session.patch(f"/api/v1/pointeuses/{pid}",
                                    json={"comm_key": ck, "odoo_token": secret,
                                          "port": 4371}).get_data(as_text=True))
    seen.append(admin_session.post(f"/api/v1/pointeuses/{pid}/token",
                                   json={"odoo_token": "AUTRE-JETON-777"}
                                   ).get_data(as_text=True))
    seen.append(admin_session.get(f"/api/v1/pointeuses/{pid}").get_data(as_text=True))
    seen.append(_audit_dump(app))
    blob = "\n".join(seen)
    for s in (secret, ck, "AUTRE-JETON-777"):
        assert s not in blob
    assert "odoo_token_enc" not in blob and "comm_key_enc" not in blob


def test_token_change(app, admin_session):
    from app.models import AuditLog, Pointeuse
    from app.pointeuse_crypto import decrypt_secret
    import uuid as _u

    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    r = admin_session.post(f"/api/v1/pointeuses/{pid}/token",
                           json={"odoo_token": " nouveau\n-jeton "})
    assert r.status_code == 200
    assert admin_session.post(f"/api/v1/pointeuses/{pid}/token",
                              json={"odoo_token": "  "}).status_code == 400
    with app.app_context():
        p = db.session.get(Pointeuse, _u.UUID(pid))
        assert decrypt_secret(p.odoo_token_enc) == "nouveau-jeton"
        a = db.session.query(AuditLog).filter_by(action="pointeuse.token").one()
        assert "nouveau" not in str(a.details) and "jeton changé" in str(a.details)


def test_patch_comm_key_empty_removes_it(app, admin_session):
    from app.models import AuditLog, Pointeuse
    import uuid as _u

    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses",
                             json=_payload(site, comm_key=5)).get_json()["id"]
    r = admin_session.patch(f"/api/v1/pointeuses/{pid}", json={"comm_key": ""})
    assert r.status_code == 200
    with app.app_context():
        assert db.session.get(Pointeuse, _u.UUID(pid)).comm_key_enc is None
        upd = db.session.query(AuditLog).filter_by(action="pointeuse.update").one()
        assert upd.details["fields"] == ["comm_key"]
    assert admin_session.get(f"/api/v1/pointeuses/{pid}").get_json()["has_comm_key"] is False
    r = admin_session.patch(f"/api/v1/pointeuses/{pid}",
                            json={"odoo_url": "http://x", "port": 4371})
    assert r.status_code == 400
    r = admin_session.patch(f"/api/v1/pointeuses/{pid}",
                            json={"port": 4371, "set_clock": True})
    assert sorted(r.get_json()["changed"]) == ["port", "set_clock"]


def test_sync_now_test_unblock(app, admin_session):
    from app.models import AuditLog, Pointeuse, utcnow
    from app.pointeuse_scheduler import aware
    import uuid as _u
    from datetime import timedelta

    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    with app.app_context():
        p = db.session.get(Pointeuse, _u.UUID(pid))
        p.next_due_at = utcnow() + timedelta(hours=1)
        p.blocked, p.blocked_message = True, "jeton refusé"
        p.alert_blocked_at = utcnow()
        db.session.commit()
    assert admin_session.get(f"/api/v1/pointeuses/{pid}").get_json()["state"] == "bloquee"
    before = utcnow()
    assert admin_session.post(f"/api/v1/pointeuses/{pid}/sync-now").status_code == 200
    with app.app_context():
        p = db.session.get(Pointeuse, _u.UUID(pid))
        assert before <= aware(p.next_due_at) <= utcnow()
        assert p.test_requested is False and p.blocked is True
        p.next_due_at = utcnow() + timedelta(hours=1)
        db.session.commit()
    assert admin_session.post(f"/api/v1/pointeuses/{pid}/test").status_code == 200
    with app.app_context():
        assert db.session.get(Pointeuse, _u.UUID(pid)).test_requested is True
    before = utcnow()
    assert admin_session.post(f"/api/v1/pointeuses/{pid}/unblock").status_code == 200
    with app.app_context():
        p = db.session.get(Pointeuse, _u.UUID(pid))
        assert p.blocked is False and p.blocked_message is None
        assert p.alert_blocked_at is None and aware(p.next_due_at) >= before
        acts = {a.action for a in db.session.query(AuditLog)}
        assert {"pointeuse.sync_now", "pointeuse.test", "pointeuse.unblock",
                "pointeuse.create"} <= acts
    assert admin_session.post(f"/api/v1/pointeuses/{_u.uuid4()}/test").status_code == 404


def test_missing_key_503(app, admin_session):
    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    app.config["POINTEUSES_KEY"] = ""
    r = admin_session.post("/api/v1/pointeuses", json=_payload(site))
    assert r.status_code == 503 and r.get_json()["error"] == "POINTEUSES_KEY manquante"
    r = admin_session.post(f"/api/v1/pointeuses/{pid}/token", json={"odoo_token": "t"})
    assert r.status_code == 503
    # Sans clé, la lecture et les actions restent possibles.
    assert admin_session.get("/api/v1/pointeuses").status_code == 200
    assert admin_session.post(f"/api/v1/pointeuses/{pid}/sync-now").status_code == 200


def test_detail_candidates_attempts_and_delete(app, admin_session):
    from app.models import Pointeuse, PointeusePc, PointeuseTentative, utcnow
    import uuid as _u
    from datetime import timedelta
    from decimal import Decimal

    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    aid, tok = _agent_online(admin_session, app, _u.UUID(site), ["10.216.1.5/24"],
                             hostname="PC-A")
    _agent_online(admin_session, app, _u.UUID(site), ["192.168.9.5/24"], hostname="PC-B")
    with app.app_context():
        p = db.session.get(Pointeuse, _u.UUID(pid))
        p.holder_agent_id = _u.UUID(aid)
        db.session.add(PointeusePc(pointeuse_id=p.id, agent_id=_u.UUID(aid),
                                   last_fail_kind="odoo_injoignable"))
        for i in range(55):
            db.session.add(PointeuseTentative(
                pointeuse_id=p.id, agent_id=_u.UUID(aid), status="ok", sent=i,
                started_at=utcnow() - timedelta(minutes=i), duration_s=Decimal("1.5")))
        db.session.commit()
    d = admin_session.get(f"/api/v1/pointeuses/{pid}").get_json()
    assert [c["hostname"] for c in d["candidates"]] == ["PC-A"]
    assert d["candidates"][0]["role"] == "titulaire"
    assert d["candidates"][0]["last_fail_kind"] == "odoo_injoignable"
    assert d["off_network_online"] == ["PC-B"]
    assert d["holder"]["hostname"] == "PC-A"
    assert len(d["tentatives"]) == 50
    assert d["tentatives"][0]["sent"] == 0 and d["tentatives"][0]["duration_s"] == 1.5
    r = admin_session.delete(f"/api/v1/pointeuses/{pid}")
    assert r.status_code == 200
    with app.app_context():
        assert db.session.query(Pointeuse).count() == 0
        assert db.session.query(PointeuseTentative).count() == 0
        assert db.session.query(PointeusePc).count() == 0
    assert admin_session.get(f"/api/v1/pointeuses/{pid}").status_code == 404


def test_list_sorted_by_site_then_name(app, admin_session):
    s2, s1 = _mk_site(app, "Sahloul"), _mk_site(app, "Alger")
    for name, s in (("Zeta", s1), ("Beta", s2), ("Alpha", s2)):
        admin_session.post("/api/v1/pointeuses", json=_payload(s, name=name))
    rows = admin_session.get("/api/v1/pointeuses").get_json()["pointeuses"]
    assert [(r["site"]["name"], r["name"]) for r in rows] == [
        ("Alger", "Zeta"), ("Sahloul", "Alpha"), ("Sahloul", "Beta")]


def test_non_object_json_body_is_400_not_500(app, admin_session):
    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    for body in ([1], "x", 5):
        for method, url in (("post", "/api/v1/pointeuses"),
                            ("patch", f"/api/v1/pointeuses/{pid}"),
                            ("post", f"/api/v1/pointeuses/{pid}/token")):
            r = getattr(admin_session, method)(url, json=body)
            assert r.status_code == 400, (method, url, body, r.status_code)


# --- Page Pointeuses du tableau de bord (rendu) ---

def test_pointeuses_pages_render_for_admin(app, admin_session):
    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    r = admin_session.get("/pointeuses")
    assert r.status_code == 200 and "Pointeuses" in r.get_data(as_text=True)
    r = admin_session.get(f"/pointeuses/{pid}")
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and "Pointeuse" in html and pid in html
    assert admin_session.get("/pointeuses/pas-un-uuid").status_code == 200


def test_pointeuses_link_in_rail_for_admin(admin_session):
    html = admin_session.get("/", follow_redirects=True).get_data(as_text=True)
    assert 'href="/pointeuses"' in html


def test_pointeuses_pages_need_login_and_admin(app, admin_session, client):
    anon = app.test_client()
    assert anon.get("/pointeuses").status_code in (302, 401, 403)
    viewer = _role_session(app, admin_session, "v2@medicofi.fr", "viewer")
    assert viewer.get("/pointeuses").status_code in (302, 403)
    assert 'href="/pointeuses"' not in viewer.get("/", follow_redirects=True).get_data(as_text=True)


def test_detail_lists_paused_pc_with_role_en_pause(app, admin_session):
    import uuid as _u
    from datetime import timedelta
    from app.models import PointeusePc, utcnow
    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    _agent_online(admin_session, app, _u.UUID(site), ["10.216.1.5/24"], hostname="PC-OK")
    aid, _ = _agent_online(admin_session, app, _u.UUID(site), ["10.216.1.6/24"],
                           hostname="PC-PAUSE")
    until = utcnow() + timedelta(minutes=9)
    with app.app_context():
        db.session.add(PointeusePc(pointeuse_id=_u.UUID(pid), agent_id=_u.UUID(aid),
                                   pause_until=until, last_fail_kind="pointeuse_injoignable"))
        db.session.commit()
    d = admin_session.get(f"/api/v1/pointeuses/{pid}").get_json()
    assert [(c["hostname"], c["role"]) for c in d["candidates"]] == [
        ("PC-OK", "candidat"), ("PC-PAUSE", "en_pause")]
    assert d["candidates"][1]["pause_until"] is not None
    assert d["candidates"][1]["last_fail_kind"] == "pointeuse_injoignable"


def test_hidden_attribute_is_effective_in_css():
    css = open(os.path.join(os.path.dirname(__file__), "..", "app", "static", "css",
                            "app.css"), encoding="utf-8").read()
    assert "[hidden]" in css and "display:none" in css.replace(" ", "")


# ==========================================================================
# Relecture finale (I1-I5, m1, m4, m9 ; décisions R8-R11)
# ==========================================================================
def _sans_jeton(app, site, **kw):
    """Pointeuse enregistrée sans jeton Odoo (et sans adresse si demandé)."""
    from app.models import Pointeuse

    with app.app_context():
        vals = {"name": "Nue", "site_id": site, "ip": "10.216.1.21",
                "odoo_url": "https://odoo.example.com"}
        vals.update(kw)
        p = Pointeuse(**vals)
        db.session.add(p)
        db.session.commit()
        return p.id


# --- I1 / R8 : test avant la mise en service, jamais de synchro sans jeton ---
def test_test_request_on_inactive_pointeuse_gives_test_job(app, two_pcs):
    from app.models import Pointeuse

    _, pid, hb = two_pcs
    with app.app_context():
        p = db.session.get(Pointeuse, pid)
        p.active, p.test_requested = False, True
        db.session.commit()
    job = hb("A-PC")["pointeuse_jobs"][0]
    assert job["kind"] == "test" and "odoo_token" not in job


def test_test_request_without_token_gives_test_job(client, app):
    with app.app_context():
        site = _site()
    pc = _agent_online(client, app, site, ["10.216.1.30/24"], hostname="A-PC")
    _sans_jeton(app, site, odoo_url=None, active=False, test_requested=True)
    job = _hb(client, pc[0], pc[1], ["10.216.1.30/24"], hostname="A-PC")["pointeuse_jobs"][0]
    assert job["kind"] == "test"


@pytest.mark.parametrize("manque", [{"odoo_token_enc": None}, {"odoo_url": None}])
def test_active_pointeuse_without_token_or_url_never_gets_sync_job(client, app, manque):
    from app.models import Pointeuse, PointeuseTentative

    with app.app_context():
        site = _site()
    pc = _agent_online(client, app, site, ["10.216.1.30/24"], hostname="A-PC")
    pid = _pointeuse(app, site)
    with app.app_context():
        p = db.session.get(Pointeuse, pid)
        for k, v in manque.items():
            setattr(p, k, v)
        db.session.commit()
    assert "pointeuse_jobs" not in _hb(client, pc[0], pc[1], ["10.216.1.30/24"], hostname="A-PC")
    with app.app_context():
        assert db.session.get(Pointeuse, pid).lease_until is None
        assert db.session.query(PointeuseTentative).count() == 0


@pytest.mark.parametrize("manque", [{"odoo_token_enc": None}, {"odoo_url": None}])
def test_sync_job_guard_even_if_due(client, app, monkeypatch, manque):
    # Garde de jobs_for_agent, indépendante de is_due : jamais de synchro sans jeton
    # ni adresse, même si une règle de « due » venait à changer.
    from app import pointeuse_scheduler as sch
    from app.models import Agent, Pointeuse, PointeuseTentative, utcnow

    with app.app_context():
        site = _site()
    _agent_online(client, app, site, ["10.216.1.30/24"], hostname="A-PC")
    pid = _pointeuse(app, site)
    with app.app_context():
        p = db.session.get(Pointeuse, pid)
        for k, v in manque.items():
            setattr(p, k, v)
        db.session.commit()
    monkeypatch.setattr(sch, "is_due", lambda p, now: True)
    with app.app_context():
        a = db.session.query(Agent).filter_by(hostname="A-PC").one()
        assert sch.jobs_for_agent(a, utcnow()) == []
        assert db.session.get(Pointeuse, pid).lease_until is None
        assert db.session.query(PointeuseTentative).count() == 0


def test_is_due_rules():
    from datetime import timedelta
    from app.models import Pointeuse, utcnow
    from app.pointeuse_scheduler import is_due

    now = utcnow()

    def mk(**kw):
        vals = {"name": "x", "active": True, "blocked": False, "test_requested": False,
                "odoo_token_enc": "chiffre", "odoo_url": "https://o.example.com",
                "next_due_at": now}
        vals.update(kw)
        return Pointeuse(**vals)

    assert is_due(mk(), now) is True
    assert is_due(mk(next_due_at=None), now) is True
    assert is_due(mk(next_due_at=now + timedelta(seconds=1)), now) is False
    assert is_due(mk(active=False), now) is False
    assert is_due(mk(blocked=True), now) is False
    assert is_due(mk(odoo_token_enc=None), now) is False
    assert is_due(mk(odoo_url=None), now) is False
    assert is_due(mk(lease_until=now + timedelta(minutes=1)), now) is False
    # Le test de lecture passe avant tout le reste, sauf une réservation en cours.
    for kw in ({"active": False}, {"blocked": True}, {"odoo_token_enc": None},
               {"odoo_url": None}, {"next_due_at": now + timedelta(hours=1)}):
        assert is_due(mk(test_requested=True, **kw), now) is True, kw
    assert is_due(mk(test_requested=True, lease_until=now), now) is False


def test_create_without_token_nor_url(app, admin_session):
    from app.models import Pointeuse
    import uuid as _u

    site = _mk_site(app)
    r = admin_session.post("/api/v1/pointeuses", json={
        "name": "Sahloul 1", "site_id": site, "ip": "10.216.1.21", "active": False})
    assert r.status_code == 201, r.get_data(as_text=True)
    assert r.get_json()["has_token"] is False
    pid = r.get_json()["id"]
    d = admin_session.get(f"/api/v1/pointeuses/{pid}").get_json()
    assert d["has_token"] is False and d["active"] is False and d["odoo_url"] is None
    # Champs vides du formulaire : comme absents.
    r = admin_session.post("/api/v1/pointeuses", json=_payload(
        site, name="Sahloul 2", odoo_url="  ", odoo_token=" \n "))
    assert r.status_code == 201 and r.get_json()["has_token"] is False
    with app.app_context():
        p = db.session.get(Pointeuse, _u.UUID(r.get_json()["id"]))
        assert p.odoo_url is None and p.odoo_token_enc is None
    # Donnés, ils restent vérifiés ; nom, emplacement et IP restent obligatoires.
    r = admin_session.post("/api/v1/pointeuses", json=_payload(site, odoo_token=5))
    assert r.status_code == 400
    assert admin_session.post("/api/v1/pointeuses", json=_payload(
        site, odoo_url="http://x.odoo.com")).status_code == 400
    for k in ("name", "site_id", "ip"):
        body = _payload(site)
        del body[k]
        assert admin_session.post("/api/v1/pointeuses", json=body).status_code == 400, k
    r = admin_session.post("/api/v1/pointeuses", json=_payload(site, name="Avec"))
    assert r.status_code == 201 and r.get_json()["has_token"] is True


def test_patch_empty_odoo_url_removes_it(app, admin_session):
    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    r = admin_session.patch(f"/api/v1/pointeuses/{pid}", json={"odoo_url": ""})
    assert r.status_code == 200 and r.get_json()["changed"] == ["odoo_url"]
    assert admin_session.get(f"/api/v1/pointeuses/{pid}").get_json()["odoo_url"] is None


# --- I2 : résultat du test visible -------------------------------------------
def test_detail_and_list_show_device_fields_and_last_test(app, admin_session):
    from datetime import timedelta
    from app.models import Pointeuse, PointeuseTentative, utcnow
    import uuid as _u

    site = _mk_site(app)
    # Le PC d'abord : son battement ne doit pas prendre de tâche de synchro ici.
    aid, _ = _agent_online(admin_session, app, _u.UUID(site), ["10.216.1.5/24"],
                           hostname="PC-A")
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    now = utcnow()
    with app.app_context():
        p = db.session.get(Pointeuse, _u.UUID(pid))
        p.serial, p.device_name, p.firmware, p.user_count = "CAD82", "X628-C", "Ver 6.60", 109
        for minutes, kind, status, ek, msg in (
                (30, "test", "ok", None, None),
                (10, "test", "error", "pointeuse_refuse", "Unauthenticated"),
                (1, "sync", "ok", None, None)):
            db.session.add(PointeuseTentative(
                pointeuse_id=p.id, agent_id=_u.UUID(aid), kind=kind, status=status,
                error_kind=ek, message=msg, record_count=71412,
                started_at=now - timedelta(minutes=minutes),
                finished_at=now - timedelta(minutes=minutes)))
        db.session.commit()
    d = admin_session.get(f"/api/v1/pointeuses/{pid}").get_json()
    assert (d["serial"], d["device_name"], d["firmware"], d["user_count"]) == (
        "CAD82", "X628-C", "Ver 6.60", 109)
    lt = d["last_test"]
    assert (lt["status"], lt["error_kind"], lt["message"], lt["hostname"]) == (
        "error", "pointeuse_refuse", "Unauthenticated", "PC-A")
    assert lt["started_at"] and lt["finished_at"]
    assert d["tentatives"][0]["record_count"] == 71412
    row = admin_session.get("/api/v1/pointeuses").get_json()["pointeuses"][0]
    assert (row["serial"], row["device_name"], row["firmware"], row["user_count"]) == (
        "CAD82", "X628-C", "Ver 6.60", 109)


def test_detail_last_test_none_without_test(app, admin_session):
    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    assert admin_session.get(f"/api/v1/pointeuses/{pid}").get_json()["last_test"] is None


# --- I3 / R9 : « À jour » seulement après une synchro récente ----------------
def test_state_of_up_to_date_needs_recent_success():
    from datetime import timedelta
    from app.models import Pointeuse, utcnow
    from app.pointeuse_scheduler import state_of

    now = utcnow()
    fenetre = timedelta(seconds=5 * 60 + 240 + 60)

    def mk(**kw):
        return Pointeuse(name="x", active=True, blocked=False, interval_min=5, **kw)

    assert state_of(mk(), now) == "en_retard"                        # jamais synchronisée
    assert state_of(mk(last_success_at=now), now) == "a_jour"
    assert state_of(mk(last_success_at=now - fenetre), now) == "a_jour"
    assert state_of(mk(last_success_at=now - fenetre - timedelta(seconds=1)), now) == "en_retard"
    p = mk(last_success_at=now - fenetre - timedelta(minutes=4))
    p.interval_min = 10                                              # fenêtre plus large
    assert state_of(p, now) == "a_jour"
    # L'ordre des priorités ne change pas.
    old = now - timedelta(days=1)
    assert state_of(mk(waiting_since=now, last_success_at=old), now) == "attente"
    assert state_of(mk(failing_since=now, waiting_since=now, last_success_at=now), now) == "echec"


# --- I4 / R10 : pauses remises à zéro ; un test raté n'aggrave rien ---------
def _deux_pc_en_pause(app, pid, aids):
    from datetime import timedelta
    from app.models import PointeusePc, utcnow

    with app.app_context():
        for aid in aids:
            db.session.add(PointeusePc(pointeuse_id=pid, agent_id=aid, consecutive_unreachable=3,
                                       pause_until=utcnow() + timedelta(hours=24),
                                       last_fail_kind="pointeuse_injoignable"))
        db.session.commit()


def _pauses(app, pid):
    from app.models import PointeusePc

    with app.app_context():
        return sorted((s.pause_until is None, s.consecutive_unreachable)
                      for s in db.session.query(PointeusePc).filter_by(pointeuse_id=pid))


def _deux_agents(app):
    from app.models import Agent

    with app.app_context():
        ids = []
        for n in ("PC-1", "PC-2"):
            a = Agent(machine_id="M-" + n, hostname=n, token_hash="x" + n)
            db.session.add(a)
            db.session.flush()
            ids.append(a.id)
        db.session.commit()
        return ids


@pytest.mark.parametrize("champ,valeur", [("ip", "10.216.1.22"), ("port", 4371),
                                          ("comm_key", "1234")])
def test_patch_connection_setting_clears_pauses(app, admin_session, champ, valeur):
    import uuid as _u

    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    _deux_pc_en_pause(app, _u.UUID(pid), _deux_agents(app))
    r = admin_session.patch(f"/api/v1/pointeuses/{pid}", json={"name": "Autre nom"})
    assert r.status_code == 200
    assert _pauses(app, _u.UUID(pid)) == [(False, 3), (False, 3)]     # rien d'autre ne lève
    r = admin_session.patch(f"/api/v1/pointeuses/{pid}", json={champ: valeur})
    assert r.status_code == 200 and champ in r.get_json()["changed"]
    assert _pauses(app, _u.UUID(pid)) == [(True, 0), (True, 0)]


@pytest.mark.parametrize("action", ["sync-now", "unblock"])
def test_sync_now_and_unblock_clear_pauses(app, admin_session, action):
    import uuid as _u

    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    _deux_pc_en_pause(app, _u.UUID(pid), _deux_agents(app))
    assert admin_session.post(f"/api/v1/pointeuses/{pid}/test").status_code == 200
    assert _pauses(app, _u.UUID(pid)) == [(False, 3), (False, 3)]     # le test, non
    assert admin_session.post(f"/api/v1/pointeuses/{pid}/{action}").status_code == 200
    assert _pauses(app, _u.UUID(pid)) == [(True, 0), (True, 0)]


@pytest.mark.parametrize("kind", ["pointeuse_injoignable", "pointeuse_erreur",
                                  "pointeuse_refuse", "odoo_refuse", "odoo_injoignable"])
def test_failed_test_report_only_closes_attempt(app, duo, clock, n8n, kind):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware

    due = clock() + timedelta(hours=1)
    with app.app_context():
        p = duo.p()
        p.test_requested, p.next_due_at = True, due
        db.session.commit()
    job = duo.job("A-PC")
    assert job["kind"] == "test"
    t = clock.advance(seconds=12)
    assert duo.report("A-PC", job["job_id"], _err(kind, "raté")).status_code == 200
    with app.app_context():
        tt = duo.tentative(job["job_id"])
        assert (tt.status, tt.error_kind, tt.message) == ("error", kind, "raté")
        s = duo.pc("A-PC")
        assert s.last_fail_kind == kind and aware(s.last_fail_at) == t
        assert s.pause_until is None and s.consecutive_unreachable == 0
        p = duo.p()
        assert p.failing_since is None and p.last_failure_at is None
        assert aware(p.next_due_at) == due and p.blocked is False
        assert p.blocked_message is None and p.alert_blocked_at is None
        assert p.alert_failure_at is None and p.lease_until is None
    assert n8n == []
    # Le même PC peut retenter tout de suite.
    with app.app_context():
        duo.p().test_requested = True
        db.session.commit()
    assert duo.job("A-PC")["kind"] == "test"


def test_expired_test_lease_does_not_escalate(app, duo, clock, n8n):
    from datetime import timedelta
    from app.pointeuse_scheduler import aware, expire_leases

    due = clock() + timedelta(hours=1)
    with app.app_context():
        p = duo.p()
        p.test_requested, p.next_due_at = True, due
        db.session.commit()
    job = duo.job("A-PC")
    with app.app_context():
        t = aware(duo.p().lease_until) + timedelta(seconds=1)
        assert expire_leases(t) == 1
    with app.app_context():
        assert duo.tentative(job["job_id"]).status == "no_report"
        s = duo.pc("A-PC")
        assert s.last_fail_kind == "no_report" and aware(s.last_fail_at) == t
        assert s.pause_until is None and s.consecutive_unreachable == 0
        p = duo.p()
        assert p.failing_since is None and p.last_failure_at is None
        assert aware(p.next_due_at) == due and p.lease_until is None
    assert n8n == []


# --- I5 / R11 : durée de la réservation donnée en secondes -------------------
def test_job_payload_has_expires_in_s(app, duo, clock):
    from datetime import timedelta

    job = duo.job("A-PC")
    assert job["expires_in_s"] == 240 and type(job["expires_in_s"]) is int
    deadline = (clock() + timedelta(seconds=240)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert job["deadline"] == deadline


# --- m1 : une pointeuse en panne ne fait pas perdre les tâches déjà prises ----
def test_one_failing_pointeuse_keeps_earlier_jobs(client, app, monkeypatch):
    from app import pointeuse_scheduler as sch
    from app.models import Pointeuse, PointeuseTentative

    with app.app_context():
        site = _site()
    pc = _agent_online(client, app, site, ["10.216.1.30/24"], hostname="A-PC")
    pa = _pointeuse(app, site)
    pb = _pointeuse(app, site, ip="10.216.1.49")
    with app.app_context():
        db.session.get(Pointeuse, pa).name = "A-Entrée"
        db.session.get(Pointeuse, pb).name = "B-Sortie"
        db.session.commit()
    vraie = sch._comm_key

    def casse(p):
        if p.id == pb:
            raise RuntimeError("panne")
        return vraie(p)

    monkeypatch.setattr(sch, "_comm_key", casse)
    jobs = _hb(client, pc[0], pc[1], ["10.216.1.30/24"], hostname="A-PC").get("pointeuse_jobs")
    assert [j["pointeuse_id"] for j in jobs or []] == [str(pa)]
    with app.app_context():
        assert db.session.get(Pointeuse, pa).lease_until is not None
        assert db.session.get(Pointeuse, pb).lease_until is None
        assert [t.pointeuse_id for t in db.session.query(PointeuseTentative)] == [pa]


# --- N1 (R12) : une mise à jour annoncée ne retient pas les tâches -----------
def test_pointeuse_job_still_given_when_agent_update_announced(app, two_pcs, monkeypatch):
    from app import api_agent
    from app.models import Pointeuse, PointeuseTentative

    _, pid, hb = two_pcs
    monkeypatch.setattr(api_agent, "_agent_update_for",
                        lambda agent: {"version": "9.9.9", "url": "x", "sha256": "y", "size": 1})
    body = hb("A-PC")
    assert body["agent_update"]["version"] == "9.9.9"
    assert [j["pointeuse_id"] for j in body["pointeuse_jobs"]] == [str(pid)]
    with app.app_context():
        assert db.session.get(Pointeuse, pid).lease_until is not None
        assert db.session.query(PointeuseTentative).count() == 1


# --- Course entre le contrôle du jeton/adresse et la réservation -------------
def test_claim_refused_when_url_removed_between_check_and_update(app, two_pcs, monkeypatch):
    from sqlalchemy import update
    from app import pointeuse_scheduler as sch
    from app.models import Pointeuse, PointeuseTentative

    _, pid, hb = two_pcs
    vraie = sch._comm_key

    def efface_puis_lit(p):  # appelée après _can_sync, avant l'UPDATE conditionnel
        db.session.execute(
            update(Pointeuse).where(Pointeuse.id == p.id).values(odoo_url=None),
            execution_options={"synchronize_session": False})
        return vraie(p)

    monkeypatch.setattr(sch, "_comm_key", efface_puis_lit)
    assert "pointeuse_jobs" not in hb("A-PC")
    with app.app_context():
        assert db.session.get(Pointeuse, pid).lease_until is None
        assert db.session.query(PointeuseTentative).count() == 0


# --- m9 : IP locales trop larges ou non précisées ignorées -------------------
def test_heartbeat_ignores_wide_or_unspecified_local_ipv4(client, app):
    import uuid
    from app.models import Agent

    aid, tok = _enroll(client)
    client.post(f"/api/v1/agents/{aid}/heartbeat", headers=_auth(tok), json={
        "metrics": {}, "local_ipv4": ["0.0.0.0/0", "0.0.0.0/8", "0.0.0.0/24", "10.0.0.5/7",
                                      "10.0.0.6/0", "10.216.1.5/8", "10.216.1.6/24"]})
    with app.app_context():
        assert db.session.get(Agent, uuid.UUID(aid)).local_ipv4 == [
            "10.216.1.5/8", "10.216.1.6/24"]


# --- Pages : formulaires (I1, m8) --------------------------------------------
def test_create_form_has_unchecked_active_and_optional_token(app, admin_session):
    import re

    html = admin_session.get("/pointeuses").get_data(as_text=True)
    active = re.search(r'<input[^>]*id="pt-active"[^>]*>', html)
    assert active and "checked" not in active.group(0)
    token = re.search(r'<input[^>]*id="pt-token"[^>]*>', html).group(0)
    url = re.search(r'<input[^>]*id="pt-url"[^>]*>', html).group(0)
    assert "required" not in token and "required" not in url


def test_detail_form_can_remove_comm_key(app, admin_session):
    site = _mk_site(app)
    pid = admin_session.post("/api/v1/pointeuses", json=_payload(site)).get_json()["id"]
    html = admin_session.get(f"/pointeuses/{pid}").get_data(as_text=True)
    assert 'id="f-comm-clear"' in html
