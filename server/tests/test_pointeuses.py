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
