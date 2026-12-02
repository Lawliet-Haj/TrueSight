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
