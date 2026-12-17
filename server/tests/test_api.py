"""Tests d'intégration TrueSight (chemin nominal).

Utilise le client de test Flask + SQLite en mémoire (TestConfig).
Couvre : enroll, heartbeat, inventory, création de commande (admin), poll agent,
remontée de résultat, et lecture côté dashboard.
"""
import os
import sys

import pytest

# Permet d'importer le paquet ``app`` depuis le dossier server/.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app  # noqa: E402
from app.config import TestConfig  # noqa: E402
from app.extensions import db  # noqa: E402


@pytest.fixture()
def app():
    """Crée une application de test isolée (SQLite mémoire, sans thread de fond)."""
    application = create_app(TestConfig)
    yield application
    # Nettoyage : on vide la base mémoire.
    with application.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture(autouse=True)
def _reset_enroll_rate_limit():
    """Réinitialise le rate-limiter mémoire de /enroll entre les tests.

    Le compteur ``_enroll_hits`` est un état global de module (par IP, fenêtre
    glissante de 60 s) : sans réinitialisation, l'accumulation des enrôlements
    des différents tests finit par déclencher le 429 et rend la suite dépendante
    de l'ordre d'exécution.
    """
    from app import api_agent, web

    api_agent._enroll_hits.clear()
    web._login_failures.clear()
    yield


@pytest.fixture()
def client(app):
    """Client de test Flask."""
    return app.test_client()


@pytest.fixture()
def admin_session(client, app):
    """Connecte le client en tant qu'admin (sans MFA) et renvoie le client."""
    resp = client.post(
        "/login",
        data={"email": TestConfig.ADMIN_EMAIL, "password": TestConfig.ADMIN_PASSWORD},
        follow_redirects=False,
    )
    # 302 vers /agents en cas de succès.
    assert resp.status_code in (302, 303)
    return client


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _enroll(client, machine_id="MACHINE-TEST-001"):
    """Enrôle un agent et renvoie (agent_id, agent_token)."""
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
    assert "agent_id" in data and "agent_token" in data
    return data["agent_id"], data["agent_token"]


def _auth(token):
    """En-tête d'authentification agent."""
    return {"Authorization": f"Bearer {token}"}


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------
def test_healthz(client):
    """Le point de santé répond OK."""
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ok"


def test_enroll_invalid_token(client):
    """Un token d'enrôlement invalide renvoie 401."""
    resp = client.post(
        "/api/v1/enroll",
        json={"enrollment_token": "mauvais", "machine_id": "X"},
    )
    assert resp.status_code == 401


def test_enroll_is_idempotent_and_rotates_token(client):
    """Réenrôler le même machine_id renvoie le même agent_id avec un nouveau token."""
    aid1, tok1 = _enroll(client, "MACHINE-IDEM")
    aid2, tok2 = _enroll(client, "MACHINE-IDEM")
    assert aid1 == aid2
    assert tok1 != tok2  # rotation du token


def test_heartbeat(client):
    """Le heartbeat met à jour l'agent, insère une métrique et renvoie la config."""
    agent_id, token = _enroll(client)
    resp = client.post(
        f"/api/v1/agents/{agent_id}/heartbeat",
        json={
            "metrics": {
                "cpu_pct": 12.34,
                "ram_used_pct": 45.6,
                "ram_total_mb": 16384,
                "disk_free": {"C:": 42.1, "D:": 870.3},
                "uptime_seconds": 123456,
                "logged_in_user": "MEDICOFI\\jdupont",
            }
        },
        headers=_auth(token),
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True
    assert body["pending_commands"] == 0
    assert "config" in body and "heartbeat_interval" in body["config"]


def test_heartbeat_requires_auth(client):
    """Le heartbeat sans Authorization renvoie 401."""
    agent_id, _ = _enroll(client)
    resp = client.post(f"/api/v1/agents/{agent_id}/heartbeat", json={"metrics": {}})
    assert resp.status_code == 401


def test_heartbeat_wrong_token(client):
    """Un token agent erroné renvoie 401."""
    agent_id, _ = _enroll(client)
    resp = client.post(
        f"/api/v1/agents/{agent_id}/heartbeat",
        json={"metrics": {}},
        headers=_auth("token-bidon"),
    )
    assert resp.status_code == 401


def test_inventory(client):
    """L'inventaire upsert le matériel et remplace le logiciel."""
    agent_id, token = _enroll(client)
    payload = {
        "hardware": {
            "manufacturer": "Dell Inc.",
            "model": "Latitude 5520",
            "serial_number": "ABC123",
            "cpu_model": "Intel Core i5-1145G7",
            "cpu_cores": 8,
            "ram_total_mb": 16384,
            "disks": [{"drive": "C:", "total_gb": 237.5, "free_gb": 42.1}],
            "mac_addresses": ["AA:BB:CC:DD:EE:FF"],
        },
        "software": [
            {"name": "Google Chrome", "version": "125.0", "publisher": "Google LLC", "install_date": "2026-01-12"},
            {"name": "7-Zip", "version": "23.01", "publisher": "Igor Pavlov", "install_date": None},
        ],
    }
    resp = client.post(f"/api/v1/agents/{agent_id}/inventory", json=payload, headers=_auth(token))
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True

    # Réinventaire avec un seul logiciel : remplacement complet.
    payload["software"] = [{"name": "Firefox", "version": "126.0", "publisher": "Mozilla"}]
    resp2 = client.post(f"/api/v1/agents/{agent_id}/inventory", json=payload, headers=_auth(token))
    assert resp2.status_code == 200


def test_command_full_cycle(client, admin_session):
    """Cycle complet : création (admin), poll agent, remontée de résultat, lecture."""
    # 1) Enrôlement agent.
    agent_id, token = _enroll(client, "MACHINE-CMD")

    # 2) Création d'une commande par l'admin.
    resp = admin_session.post(
        f"/api/v1/agents/{agent_id}/commands",
        json={"shell": "powershell", "command_text": "Get-Service spooler", "timeout_seconds": 60},
    )
    assert resp.status_code == 201, resp.get_data(as_text=True)
    command_id = resp.get_json()["command_id"]

    # 3) Le heartbeat doit signaler 1 commande en attente.
    hb = client.post(f"/api/v1/agents/{agent_id}/heartbeat", json={"metrics": {}}, headers=_auth(token))
    assert hb.get_json()["pending_commands"] == 1

    # 4) L'agent récupère la commande (pending -> dispatched).
    poll = client.get(f"/api/v1/agents/{agent_id}/commands", headers=_auth(token))
    assert poll.status_code == 200
    cmds = poll.get_json()["commands"]
    assert len(cmds) == 1
    assert cmds[0]["id"] == command_id
    assert cmds[0]["shell"] == "powershell"

    # Un second poll ne renvoie plus rien (déjà dispatched).
    poll2 = client.get(f"/api/v1/agents/{agent_id}/commands", headers=_auth(token))
    assert poll2.get_json()["commands"] == []

    # 5) L'agent remonte le résultat.
    res = client.post(
        f"/api/v1/commands/{command_id}/result",
        json={"exit_code": 0, "stdout": "Running  Spooler", "stderr": "", "duration_seconds": 1.23},
        headers=_auth(token),
    )
    assert res.status_code == 200
    assert res.get_json()["ok"] is True

    # 6) Lecture côté dashboard : statut done + résultat.
    status = admin_session.get(f"/api/v1/commands/{command_id}")
    assert status.status_code == 200
    sdata = status.get_json()
    assert sdata["status"] == "done"
    assert sdata["result"]["exit_code"] == 0
    assert "Spooler" in sdata["result"]["stdout"]


def test_command_error_status(client, admin_session):
    """Un exit_code non nul passe la commande en statut 'error'."""
    agent_id, token = _enroll(client, "MACHINE-ERR")
    resp = admin_session.post(
        f"/api/v1/agents/{agent_id}/commands",
        json={"shell": "cmd", "command_text": "exit 1"},
    )
    command_id = resp.get_json()["command_id"]
    client.get(f"/api/v1/agents/{agent_id}/commands", headers=_auth(token))
    client.post(
        f"/api/v1/commands/{command_id}/result",
        json={"exit_code": 1, "stdout": "", "stderr": "échec", "duration_seconds": 0.5},
        headers=_auth(token),
    )
    status = admin_session.get(f"/api/v1/commands/{command_id}")
    assert status.get_json()["status"] == "error"


def test_dashboard_requires_login(client):
    """L'API dashboard renvoie 401 sans session."""
    resp = client.get("/api/v1/agents", headers={"Accept": "application/json"})
    assert resp.status_code == 401


def test_dashboard_list_and_detail(client, admin_session):
    """La liste et le détail des agents sont accessibles à un admin connecté."""
    agent_id, token = _enroll(client, "MACHINE-DASH")
    client.post(
        f"/api/v1/agents/{agent_id}/heartbeat",
        json={"metrics": {"cpu_pct": 5.0, "ram_used_pct": 30.0}},
        headers=_auth(token),
    )

    listing = admin_session.get("/api/v1/agents")
    assert listing.status_code == 200
    agents = listing.get_json()
    assert any(a["id"] == agent_id for a in agents)
    # L'agent vient d'émettre un heartbeat -> online.
    target = next(a for a in agents if a["id"] == agent_id)
    assert target["status"] == "online"

    detail = admin_session.get(f"/api/v1/agents/{agent_id}")
    assert detail.status_code == 200
    assert detail.get_json()["hostname"] == "PC-TEST-01"


def test_command_creation_requires_admin(client):
    """La création de commande sans session admin est refusée (401)."""
    agent_id, _ = _enroll(client, "MACHINE-NOADMIN")
    resp = client.post(
        f"/api/v1/agents/{agent_id}/commands",
        json={"shell": "cmd", "command_text": "dir"},
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 401


def test_metrics_endpoint(client, admin_session):
    """Les métriques sont renvoyées en série temporelle."""
    agent_id, token = _enroll(client, "MACHINE-METRICS")
    client.post(
        f"/api/v1/agents/{agent_id}/heartbeat",
        json={"metrics": {"cpu_pct": 10.0, "ram_used_pct": 20.0, "disk_free": {"C:": 50.0}, "uptime_seconds": 100}},
        headers=_auth(token),
    )
    resp = admin_session.get(f"/api/v1/agents/{agent_id}/metrics?hours=24")
    assert resp.status_code == 200
    rows = resp.get_json()
    assert len(rows) >= 1
    assert rows[0]["cpu_pct"] == 10.0


def test_audit_records_command_creation(client, admin_session):
    """La création d'une commande génère une entrée d'audit lisible par l'admin."""
    agent_id, _ = _enroll(client, "MACHINE-AUDIT")
    admin_session.post(
        f"/api/v1/agents/{agent_id}/commands",
        json={"shell": "powershell", "command_text": "Get-Date"},
    )
    resp = admin_session.get("/api/v1/audit?limit=50")
    assert resp.status_code == 200
    actions = [e["action"] for e in resp.get_json()]
    assert "command.create" in actions
    assert "login.success" in actions


# --------------------------------------------------------------------------
# Bureau à distance (remote sessions) — R1+R2
# --------------------------------------------------------------------------
def test_remote_session_create_by_admin(client, admin_session):
    """Un admin crée une session de bureau à distance : 201 + token + ws_url viewer."""
    agent_id, _ = _enroll(client, "MACHINE-REMOTE")

    resp = admin_session.post(f"/api/v1/agents/{agent_id}/remote-session")
    assert resp.status_code == 201, resp.get_data(as_text=True)
    data = resp.get_json()
    assert "session_id" in data
    assert data.get("token")  # jeton en clair non vide
    assert data["ws_url"].endswith(f"/ws/remote/viewer?token={data['token']}")
    # Le scheme WebSocket est dérivé du host (ws en test http, jamais http://).
    assert data["ws_url"].startswith(("ws://", "wss://"))

    # L'audit enregistre remote.start.
    audit = admin_session.get("/api/v1/audit?limit=50")
    assert "remote.start" in [e["action"] for e in audit.get_json()]

    # Le statut de la session est consultable et vaut 'requested' avant appariement.
    status = admin_session.get(f"/api/v1/remote-sessions/{data['session_id']}")
    assert status.status_code == 200
    assert status.get_json()["status"] == "requested"


def test_quick_actions_run_in_the_right_context(app, client, admin_session):
    """Verrouiller / Deconnecter / Message doivent viser la SESSION de la personne.

    L'agent tourne en session 0 : « LockWorkStation » y verrouille un bureau
    invisible et « shutdown /l » y deconnecte la session 0. Ces boutons ne
    faisaient donc rien. Le redemarrage, lui, est une action machine et reste
    en SYSTEM (il doit marcher meme sans personne connectee).
    """
    from app.models import Command
    import uuid as _u

    attendu = {"lock": "user", "logoff": "user", "message": "user", "restart": "system"}
    for action, contexte in attendu.items():
        agent_id, _ = _enroll(client, f"CTX-{action}")
        payload = {"action": action}
        if action == "message":
            payload["text"] = "coucou"
        r = admin_session.post(f"/api/v1/agents/{agent_id}/quick-action", json=payload)
        assert r.status_code == 201, (action, r.get_data(as_text=True))
        with app.app_context():
            cmd = db.session.get(Command, _u.UUID(r.get_json()["command_id"]))
            assert cmd.run_as == contexte, (action, cmd.run_as, cmd.command_text)


def test_bulk_quick_action_keeps_the_context(app, client, admin_session):
    """Le contexte est aussi respecte en action GROUPEE (meme table de reference)."""
    from app.models import Command
    a1, _ = _enroll(client, "CTX-BULK-1")
    a2, _ = _enroll(client, "CTX-BULK-2")
    r = admin_session.post("/api/v1/agents/bulk", json={
        "agent_ids": [a1, a2], "kind": "quick", "action": "lock"})
    assert r.status_code == 201
    with app.app_context():
        rows = db.session.query(Command).filter(Command.run_as == "user").all()
        assert len(rows) >= 2
        assert all("LockWorkStation" in c.command_text for c in rows)


def test_bulk_script_stays_in_system(app, client, admin_session):
    """Un script d'administration reste en SYSTEM : c'est ce qu'on attend d'un RMM."""
    from app.models import Command
    import uuid as _u
    agent_id, _ = _enroll(client, "CTX-SCRIPT")
    r = admin_session.post("/api/v1/agents/bulk", json={
        "agent_ids": [agent_id], "kind": "command", "shell": "powershell",
        "command_text": "Get-Date"})
    assert r.status_code == 201
    cid = r.get_json()["results"][0]["command_id"]
    with app.app_context():
        assert db.session.get(Command, _u.UUID(cid)).run_as == "system"


def test_agent_receives_the_execution_context(app, client, admin_session):
    """L'agent recoit run_as dans sa file : sans ce champ il ne saurait pas ou executer."""
    agent_id, token = _enroll(client, "CTX-FILE")
    admin_session.post(f"/api/v1/agents/{agent_id}/quick-action", json={"action": "lock"})
    pulled = client.get(f"/api/v1/agents/{agent_id}/commands", headers=_auth(token))
    assert pulled.status_code == 200
    cmds = pulled.get_json()["commands"]
    assert len(cmds) == 1
    assert cmds[0]["run_as"] == "user", cmds[0]


def test_bulk_command_groups_into_one_batch(app, client, admin_session):
    """Un script envoye a plusieurs postes forme UN lot, relisible d'un seul coup.

    Sans identifiant de lot, il fallait ouvrir la fiche de chaque poste pour lire
    sa sortie — ce qui rendait l'execution groupee peu exploitable.
    """
    # _enroll() fixe le hostname a PC-TEST-01 : ici il faut deux noms distincts
    # pour verifier le regroupement par poste, donc on passe par _enroll_raw.
    r1 = _enroll_raw(client, "machine-lot-a", "LOT-A", hardware_id="HW-LOT-A").get_json()
    r2 = _enroll_raw(client, "machine-lot-b", "LOT-B", hardware_id="HW-LOT-B").get_json()
    a1, t1 = r1["agent_id"], r1["agent_token"]
    a2, t2 = r2["agent_id"], r2["agent_token"]

    sent = admin_session.post("/api/v1/agents/bulk", json={
        "agent_ids": [a1, a2], "kind": "command", "shell": "powershell",
        "command_text": "Get-Date", "timeout_seconds": 60,
    })
    assert sent.status_code == 201, sent.get_data(as_text=True)
    body = sent.get_json()
    assert body["count"] == 2
    batch = body["batch_id"]
    assert batch

    # Le lot est lisible immediatement : deux postes, tout en attente.
    got = admin_session.get(f"/api/v1/command-batches/{batch}")
    assert got.status_code == 200
    d = got.get_json()
    assert d["total"] == 2
    assert d["tally"] == {"pending": 2, "done": 0, "failed": 0}
    assert d["command_text"] == "Get-Date"
    assert sorted(i["hostname"] for i in d["items"]) == ["LOT-A", "LOT-B"]

    # Chaque agent recupere SA commande puis renvoie un resultat different.
    for agent_id, token, code, out in ((a1, t1, 0, "ok"), (a2, t2, 3, "boum")):
        pulled = client.get(f"/api/v1/agents/{agent_id}/commands", headers=_auth(token))
        cid = pulled.get_json()["commands"][0]["id"]
        posted = client.post(f"/api/v1/commands/{cid}/result", headers=_auth(token), json={
            "exit_code": code, "stdout": out, "stderr": "", "duration_seconds": 1.5,
        })
        assert posted.status_code in (200, 201)

    d = admin_session.get(f"/api/v1/command-batches/{batch}").get_json()
    # Un code de retour non nul est un ECHEC, meme si la commande a bien tourne.
    assert d["tally"] == {"pending": 0, "done": 1, "failed": 1}, d["tally"]
    par_poste = {i["hostname"]: i for i in d["items"]}
    assert par_poste["LOT-A"]["outcome"] == "done"
    assert par_poste["LOT-A"]["stdout"] == "ok"
    assert par_poste["LOT-B"]["outcome"] == "failed"
    assert par_poste["LOT-B"]["exit_code"] == 3


def test_command_batch_requires_admin_and_valid_id(app, client, admin_session):
    """Lot inconnu -> 404, identifiant malforme -> 400, lecture reservee aux admins."""
    import uuid as _u
    assert admin_session.get(f"/api/v1/command-batches/{_u.uuid4()}").status_code == 404
    assert admin_session.get("/api/v1/command-batches/pas-un-uuid").status_code == 400

    _invite_and_activate(admin_session, app, "ro-lot@medicofi.fr", "lecture12345", "viewer")
    viewer = _new_session(app, "ro-lot@medicofi.fr", "lecture12345")
    r = viewer.get(f"/api/v1/command-batches/{_u.uuid4()}")
    assert r.status_code in (302, 403), r.status_code


def test_single_command_has_no_batch(client, admin_session):
    """Une commande unitaire ne porte pas de lot (batch_id NULL) : pas de melange."""
    agent_id, _ = _enroll(client, "LOT-SOLO")
    r = admin_session.post(f"/api/v1/agents/{agent_id}/commands", json={
        "shell": "powershell", "command_text": "Get-Date"})
    assert r.status_code == 201
    from app.models import Command
    import uuid as _u
    with client.application.app_context():
        cmd = db.session.get(Command, _u.UUID(r.get_json()["command_id"]))
        assert cmd.batch_id is None


def test_remote_window_page_renders_for_admin(client, admin_session):
    """La fenêtre dédiée s'ouvre pour un admin et contient bien le panneau distant."""
    agent_id, _ = _enroll(client, "MACHINE-FENETRE")
    r = admin_session.get(f"/agents/{agent_id}/remote")
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    html = r.get_data(as_text=True)
    # Le gabarit partagé est bien inclus (mêmes identifiants que l'onglet).
    assert 'id="pv-remote-canvas"' in html
    assert 'id="remote-start"' in html
    # Mise en page « seule à l'écran » + agent transmis au JS.
    assert "solo-remote" in html
    assert agent_id in html


def test_remote_window_requires_admin(app, client, admin_session):
    """Un compte lecture seule n'ouvre pas la fenêtre de prise en main."""
    agent_id, _ = _enroll(client, "MACHINE-FENETRE-RO")
    _invite_and_activate(admin_session, app, "ro@medicofi.fr", "lecture12345", "viewer")
    viewer = _new_session(app, "ro@medicofi.fr", "lecture12345")
    r = viewer.get(f"/agents/{agent_id}/remote")
    assert r.status_code in (302, 403), r.status_code


def test_remote_window_unknown_agent_is_404(client, admin_session):
    """Poste inconnu → 404 (et non une page vide qui attendrait une session)."""
    import uuid as _u
    assert admin_session.get(f"/agents/{_u.uuid4()}/remote").status_code == 404
    assert admin_session.get("/agents/pas-un-uuid/remote").status_code == 404


def test_remote_session_payload_names_the_operator(client, admin_session):
    """La signalisation nomme l'admin : l'agent l'affiche sur le poste (confidentialité).

    La personne assise devant l'écran doit pouvoir voir QUI le regarde, pas
    seulement qu'une session est en cours.
    """
    agent_id, token = _enroll(client, "MACHINE-OPERATEUR")
    created = admin_session.post(f"/api/v1/agents/{agent_id}/remote-session")
    assert created.status_code == 201

    hb = client.post(
        f"/api/v1/agents/{agent_id}/heartbeat",
        json={"metrics": {"cpu_pct": 1}},
        headers=_auth(token),
    )
    payload = hb.get_json()["remote_session"]
    assert payload is not None, "la session n'a pas été signalée à l'agent"
    assert payload["operator"] == TestConfig.ADMIN_EMAIL, payload


def test_remote_session_requires_admin(client):
    """Créer une session de bureau à distance sans session admin est refusé (401/403)."""
    agent_id, _ = _enroll(client, "MACHINE-REMOTE-NOADMIN")
    resp = client.post(
        f"/api/v1/agents/{agent_id}/remote-session",
        headers={"Accept": "application/json"},
    )
    assert resp.status_code in (401, 403)


def test_remote_session_signaled_to_agent(client, admin_session):
    """Après création, la réponse GET /commands de l'agent inclut le champ remote_session."""
    agent_id, token = _enroll(client, "MACHINE-REMOTE-SIGNAL")

    # Avant toute session : le champ est présent mais nul.
    poll0 = client.get(f"/api/v1/agents/{agent_id}/commands", headers=_auth(token))
    assert poll0.status_code == 200
    assert "remote_session" in poll0.get_json()
    assert poll0.get_json()["remote_session"] is None

    # L'admin demande une session.
    created = admin_session.post(f"/api/v1/agents/{agent_id}/remote-session")
    expected_token = created.get_json()["token"]
    expected_session_id = created.get_json()["session_id"]

    # L'agent voit désormais la signalisation (avec le jeton + ws_url agent).
    poll = client.get(f"/api/v1/agents/{agent_id}/commands", headers=_auth(token))
    rs = poll.get_json()["remote_session"]
    assert rs is not None
    assert rs["session_id"] == expected_session_id
    assert rs["token"] == expected_token
    assert rs["ws_url"].endswith(f"/ws/remote/agent?token={expected_token}")

    # Le heartbeat porte la même signalisation.
    hb = client.post(
        f"/api/v1/agents/{agent_id}/heartbeat", json={"metrics": {}}, headers=_auth(token)
    )
    hb_rs = hb.get_json()["remote_session"]
    assert hb_rs is not None
    assert hb_rs["session_id"] == expected_session_id


# --------------------------------------------------------------------------
# Terminal interactif (remote sessions kind='terminal')
# --------------------------------------------------------------------------
def test_remote_session_terminal_create(client, admin_session):
    """Une session kind='terminal' shell='powershell' : 201 + kind/shell renvoyés."""
    agent_id, _ = _enroll(client, "MACHINE-TERMINAL")

    resp = admin_session.post(
        f"/api/v1/agents/{agent_id}/remote-session",
        json={"kind": "terminal", "shell": "powershell"},
    )
    assert resp.status_code == 201, resp.get_data(as_text=True)
    data = resp.get_json()
    assert data["kind"] == "terminal"
    assert data["shell"] == "powershell"
    # Le ws_url reste sur le chemin viewer, inchangé par le kind.
    assert data["ws_url"].endswith(f"/ws/remote/viewer?token={data['token']}")


def test_remote_session_default_kind_remote(client, admin_session):
    """Sans body, kind vaut 'remote' et shell est nul."""
    agent_id, _ = _enroll(client, "MACHINE-DEFAULT-KIND")
    resp = admin_session.post(f"/api/v1/agents/{agent_id}/remote-session")
    assert resp.status_code == 201
    data = resp.get_json()
    assert data["kind"] == "remote"
    assert data["shell"] is None


def test_remote_session_terminal_signaled_to_agent(client, admin_session):
    """GET /commands renvoie remote_session avec kind quand une session terminal est demandée."""
    agent_id, token = _enroll(client, "MACHINE-TERMINAL-SIGNAL")

    admin_session.post(
        f"/api/v1/agents/{agent_id}/remote-session",
        json={"kind": "terminal", "shell": "cmd"},
    )

    poll = client.get(f"/api/v1/agents/{agent_id}/commands", headers=_auth(token))
    rs = poll.get_json()["remote_session"]
    assert rs is not None
    assert rs["kind"] == "terminal"
    assert rs["shell"] == "cmd"


# --------------------------------------------------------------------------
# Actions rapides (quick-action)
# --------------------------------------------------------------------------
def test_quick_action_lock(client, admin_session):
    """Une action rapide 'lock' (admin) : 201 + command_id + command_text attendu."""
    agent_id, token = _enroll(client, "MACHINE-QUICK-LOCK")

    resp = admin_session.post(
        f"/api/v1/agents/{agent_id}/quick-action", json={"action": "lock"}
    )
    assert resp.status_code == 201, resp.get_data(as_text=True)
    command_id = resp.get_json()["command_id"]

    # La commande créée a le bon command_text et le shell cmd.
    poll = client.get(f"/api/v1/agents/{agent_id}/commands", headers=_auth(token))
    cmds = poll.get_json()["commands"]
    assert len(cmds) == 1
    assert cmds[0]["id"] == command_id
    assert cmds[0]["shell"] == "cmd"
    assert cmds[0]["command_text"] == "rundll32.exe user32.dll,LockWorkStation"


def test_quick_action_restart_goes_through_powershell(client, admin_session):
    """« Redemarrer » passe par PowerShell en SYSTEM, avec le vrai code de shutdown.

    En cmd, l'agent lance [cmd.exe, "/c", texte] via subprocess, qui reecrit
    les guillemets du commentaire de shutdown en \\" : shutdown repondait
    « Syntaxe » et le bouton n'a jamais redemarre aucun poste (8 echecs sur 8
    en production). PowerShell recoit le script en -EncodedCommand, intact.
    """
    agent_id, token = _enroll(client, "MACHINE-QUICK-RESTART")
    resp = admin_session.post(
        f"/api/v1/agents/{agent_id}/quick-action", json={"action": "restart"}
    )
    assert resp.status_code == 201, resp.get_data(as_text=True)
    cmds = client.get(f"/api/v1/agents/{agent_id}/commands",
                      headers=_auth(token)).get_json()["commands"]
    assert len(cmds) == 1
    cmd = cmds[0]
    assert cmd["shell"] == "powershell"
    assert cmd["run_as"] == "system"
    assert "shutdown.exe\" /r /t 5 /c 'TrueSight" in cmd["command_text"]
    assert cmd["command_text"].rstrip().endswith("exit $LASTEXITCODE")


def test_bulk_quick_restart_goes_through_powershell(app, client, admin_session):
    """L'action groupee « Redemarrer » prend la meme commande que le bouton du poste."""
    from app.models import Command
    import uuid as _u
    a1, _ = _enroll(client, "BULK-RESTART-1")
    r = admin_session.post("/api/v1/agents/bulk", json={
        "agent_ids": [a1], "kind": "quick", "action": "restart"})
    assert r.status_code == 201, r.get_data(as_text=True)
    cid = r.get_json()["results"][0]["command_id"]
    with app.app_context():
        cmd = db.session.get(Command, _u.UUID(cid))
        assert cmd.shell == "powershell"
        assert cmd.run_as == "system"
        assert "shutdown.exe" in cmd.command_text


def test_no_cmd_quick_action_carries_double_quotes():
    """Une action rapide en cmd ne doit contenir AUCUN guillemet double.

    L'agent passe la commande a cmd.exe par subprocess (list2cmdline), qui
    reecrit chaque " en \\" ; cmd ne connait pas cet echappement et l'argument
    arrive mutile. C'est exactement ce qui cassait « Redemarrer ».
    """
    from app.api_dashboard import _QUICK_ACTIONS
    for action, (shell, text, _run_as) in _QUICK_ACTIONS.items():
        assert shell in ("cmd", "powershell"), action
        if shell == "cmd":
            assert '"' not in text, (action, text)


def test_quick_action_requires_admin(client):
    """Une action rapide sans session admin est refusée (401/403)."""
    agent_id, _ = _enroll(client, "MACHINE-QUICK-NOADMIN")
    resp = client.post(
        f"/api/v1/agents/{agent_id}/quick-action",
        json={"action": "lock"},
        headers={"Accept": "application/json"},
    )
    assert resp.status_code in (401, 403)


def test_quick_action_message_requires_text(client, admin_session):
    """Une action 'message' sans texte renvoie 400."""
    agent_id, _ = _enroll(client, "MACHINE-QUICK-MSG")
    resp = admin_session.post(
        f"/api/v1/agents/{agent_id}/quick-action",
        json={"action": "message", "text": ""},
    )
    assert resp.status_code == 400


# --------------------------------------------------------------------------
# Alertes (GET /api/v1/alerts)
# --------------------------------------------------------------------------
def _seed_alert(app, agent_id, rule_type, threshold, resolved=False):
    """Crée directement une alerte (et sa règle si besoin) en base pour les tests."""
    import uuid as _uuid

    from app.extensions import db
    from app.models import Alert, AlertRule, utcnow

    with app.app_context():
        rule = db.session.query(AlertRule).filter_by(type=rule_type).first()
        if rule is None:
            rule = AlertRule(type=rule_type, threshold=threshold, is_active=True)
            db.session.add(rule)
            db.session.flush()
        alert = Alert(
            agent_id=_uuid.UUID(str(agent_id)),
            rule_id=rule.id,
            triggered_at=utcnow(),
            resolved_at=utcnow() if resolved else None,
            notified=False,
        )
        db.session.add(alert)
        db.session.commit()
        return alert.id


def test_alerts_requires_login(client):
    """L'API des alertes renvoie 401 sans session."""
    resp = client.get("/api/v1/alerts", headers={"Accept": "application/json"})
    assert resp.status_code == 401


def test_alerts_list_structure_and_status_filter(client, admin_session, app):
    """La liste des alertes a la bonne structure et le filtre status fonctionne."""
    agent_id, _ = _enroll(client, "MACHINE-ALERTS")
    _seed_alert(app, agent_id, "cpu_high", 90.0, resolved=False)
    _seed_alert(app, agent_id, "disk_low", 10.0, resolved=True)

    # Défaut : status=active -> seules les alertes non résolues.
    resp = admin_session.get("/api/v1/alerts")
    assert resp.status_code == 200
    active = resp.get_json()
    assert len(active) == 1
    a = active[0]
    for key in (
        "id", "agent_id", "hostname", "type", "threshold",
        "triggered_at", "resolved_at", "notified", "active",
    ):
        assert key in a
    assert a["hostname"] == "PC-TEST-01"
    assert a["type"] == "cpu_high"
    assert a["threshold"] == 90.0
    assert a["active"] is True
    assert a["resolved_at"] is None
    assert a["notified"] is False

    # status=all -> les deux alertes (active + résolue).
    resp_all = admin_session.get("/api/v1/alerts?status=all")
    assert resp_all.status_code == 200
    rows = resp_all.get_json()
    assert len(rows) == 2
    assert any(r["active"] is False and r["resolved_at"] is not None for r in rows)


# --------------------------------------------------------------------------
# Inventaire logiciel agrégé (GET /api/v1/inventory/software)
# --------------------------------------------------------------------------
def _post_inventory(client, agent_id, token, software):
    """Pousse un inventaire (matériel minimal + logiciels) pour un agent."""
    payload = {
        "hardware": {"manufacturer": "Dell Inc.", "model": "Latitude"},
        "software": software,
    }
    resp = client.post(
        f"/api/v1/agents/{agent_id}/inventory", json=payload, headers=_auth(token)
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)


def test_inventory_software_aggregation_and_filter(client, admin_session):
    """L'inventaire logiciel est agrégé (agent_count) et filtrable via q."""
    aid1, tok1 = _enroll(client, "MACHINE-INV-1")
    aid2, tok2 = _enroll(client, "MACHINE-INV-2")

    chrome = {"name": "Google Chrome", "version": "125.0", "publisher": "Google LLC"}
    seven = {"name": "7-Zip", "version": "23.01", "publisher": "Igor Pavlov"}
    firefox = {"name": "Mozilla Firefox", "version": "126.0", "publisher": "Mozilla"}

    # Chrome sur les deux postes -> agent_count = 2 ; 7-Zip et Firefox sur un seul.
    _post_inventory(client, aid1, tok1, [chrome, seven])
    _post_inventory(client, aid2, tok2, [chrome, firefox])

    resp = admin_session.get("/api/v1/inventory/software")
    assert resp.status_code == 200
    rows = resp.get_json()
    by_name = {r["name"]: r for r in rows}
    assert by_name["Google Chrome"]["agent_count"] == 2
    assert by_name["Google Chrome"]["version"] == "125.0"
    assert by_name["Google Chrome"]["publisher"] == "Google LLC"
    assert by_name["7-Zip"]["agent_count"] == 1
    # Tri par name croissant.
    names = [r["name"] for r in rows]
    assert names == sorted(names)

    # Filtre q insensible à la casse sur le nom.
    resp_q = admin_session.get("/api/v1/inventory/software?q=chrome")
    assert resp_q.status_code == 200
    q_rows = resp_q.get_json()
    assert len(q_rows) == 1
    assert q_rows[0]["name"] == "Google Chrome"

    # Filtre q sur l'éditeur.
    resp_pub = admin_session.get("/api/v1/inventory/software?q=mozilla")
    assert {r["name"] for r in resp_pub.get_json()} == {"Mozilla Firefox"}


# --------------------------------------------------------------------------
# Réglages — mot de passe
# --------------------------------------------------------------------------
def test_settings_password_change_success(client, admin_session):
    """Changer le mot de passe avec le bon ancien et un nouveau valide : 200."""
    resp = admin_session.post(
        "/api/v1/settings/password",
        json={
            "current_password": TestConfig.ADMIN_PASSWORD,
            "new_password": "nouveau-mot-de-passe-1",
        },
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()["ok"] is True

    # L'audit enregistre settings.password.
    audit = admin_session.get("/api/v1/audit?limit=50")
    assert "settings.password" in [e["action"] for e in audit.get_json()]


def test_settings_password_wrong_current(client, admin_session):
    """Un mot de passe actuel erroné renvoie 401."""
    resp = admin_session.post(
        "/api/v1/settings/password",
        json={"current_password": "faux", "new_password": "nouveau-mot-de-passe-1"},
    )
    assert resp.status_code == 401


def test_settings_password_too_short(client, admin_session):
    """Un nouveau mot de passe de moins de 8 caractères renvoie 400."""
    resp = admin_session.post(
        "/api/v1/settings/password",
        json={"current_password": TestConfig.ADMIN_PASSWORD, "new_password": "court"},
    )
    assert resp.status_code == 400


# --------------------------------------------------------------------------
# Réglages — MFA (cycle setup -> enable -> disable)
# --------------------------------------------------------------------------
def test_settings_mfa_setup_enable_disable_cycle(client, admin_session):
    """Cycle MFA complet : statut initial, setup, enable (code TOTP), disable."""
    import pyotp

    # Statut initial : désactivé.
    status0 = admin_session.get("/api/v1/settings/mfa")
    assert status0.status_code == 200
    assert status0.get_json()["enabled"] is False

    # Setup : renvoie un secret + URI otpauth + QR PNG en data-URI.
    setup = admin_session.post("/api/v1/settings/mfa/setup")
    assert setup.status_code == 200
    sdata = setup.get_json()
    assert sdata["secret"]
    assert sdata["otpauth_uri"].startswith("otpauth://totp/")
    assert "issuer=TrueSight" in sdata["otpauth_uri"]
    assert sdata["qr_png_base64"].startswith("data:image/png;base64,")

    # Enable avec un mauvais code -> 400.
    bad = admin_session.post("/api/v1/settings/mfa/enable", json={"code": "000000"})
    assert bad.status_code == 400

    # Enable avec le bon code TOTP calculé depuis le secret en attente -> 200.
    code = pyotp.TOTP(sdata["secret"]).now()
    enable = admin_session.post("/api/v1/settings/mfa/enable", json={"code": code})
    assert enable.status_code == 200, enable.get_data(as_text=True)
    assert enable.get_json()["ok"] is True

    # Le statut est désormais activé.
    status1 = admin_session.get("/api/v1/settings/mfa")
    assert status1.get_json()["enabled"] is True

    # Disable avec un mauvais mot de passe -> 401.
    bad_disable = admin_session.post(
        "/api/v1/settings/mfa/disable", json={"password": "faux"}
    )
    assert bad_disable.status_code == 401

    # Disable avec le bon mot de passe -> 200, MFA désactivé.
    disable = admin_session.post(
        "/api/v1/settings/mfa/disable",
        json={"password": TestConfig.ADMIN_PASSWORD},
    )
    assert disable.status_code == 200
    assert disable.get_json()["ok"] is True

    status2 = admin_session.get("/api/v1/settings/mfa")
    assert status2.get_json()["enabled"] is False

    # L'audit contient enable + disable.
    actions = [e["action"] for e in admin_session.get("/api/v1/audit?limit=50").get_json()]
    assert "settings.mfa.enable" in actions
    assert "settings.mfa.disable" in actions


def test_settings_mfa_enable_without_pending(client, admin_session):
    """Enable sans secret en attente renvoie 400."""
    resp = admin_session.post("/api/v1/settings/mfa/enable", json={"code": "123456"})
    assert resp.status_code == 400


# --------------------------------------------------------------------------
# Gestion des accès (superadmin) — /api/v1/users
# --------------------------------------------------------------------------
def test_seeded_admin_is_superadmin(client, admin_session):
    """Le compte initial (ADMIN_EMAIL) est promu/créé super-administrateur."""
    me = next(u for u in admin_session.get("/api/v1/users").get_json() if u["is_self"])
    assert me["role"] == "superadmin"


def test_users_unauthenticated(client):
    """Sans session, la gestion des accès renvoie 401."""
    assert client.get("/api/v1/users", headers={"Accept": "application/json"}).status_code == 401


def test_users_management_forbidden_for_admin(app, client, admin_session):
    """Un simple administrateur (non superadmin) ne peut pas gérer les accès (403)."""
    _invite_and_activate(admin_session, app, "adm@medicofi.fr", "adminpass1", "admin")

    admin_session.get("/logout")
    login = admin_session.post(
        "/login", data={"email": "adm@medicofi.fr", "password": "adminpass1"}
    )
    assert login.status_code in (302, 303)

    assert admin_session.get(
        "/api/v1/users", headers={"Accept": "application/json"}
    ).status_code == 403
    assert admin_session.post(
        "/api/v1/users",
        json={"email": "z@z.fr", "name": "Zed", "role": "viewer"},
    ).status_code == 403


def test_user_management_cycle(app, client, admin_session):
    """CRUD complet d'un accès par le superadmin + validations + audit."""
    # Validations de création : plus aucun mot de passe n'est accepté ici, mais
    # le NOM devient obligatoire (un compte sans nom n'est pas traçable).
    assert admin_session.post(
        "/api/v1/users", json={"email": "bad", "name": "Bad", "role": "viewer"}
    ).status_code == 400
    assert admin_session.post(
        "/api/v1/users", json={"email": "a@b.fr", "name": "", "role": "viewer"}
    ).status_code == 400
    assert admin_session.post(
        "/api/v1/users", json={"email": "a@b.fr", "name": "Roi", "role": "king"}
    ).status_code == 400

    # Création OK : la réponse porte le lien d'invitation.
    created = admin_session.post(
        "/api/v1/users",
        json={"email": "op@medicofi.fr", "name": "Operateur", "role": "admin"},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    uid = created.get_json()["id"]
    assert "/invitation/" in created.get_json()["invitation"]["lien"]

    # E-mail en doublon -> 409.
    assert admin_session.post(
        "/api/v1/users",
        json={"email": "op@medicofi.fr", "name": "Doublon", "role": "viewer"},
    ).status_code == 409

    # Changement de rôle, activation/désactivation, reset de mot de passe.
    assert admin_session.post(f"/api/v1/users/{uid}/role", json={"role": "viewer"}).status_code == 200
    assert admin_session.post(f"/api/v1/users/{uid}/active", json={"active": False}).status_code == 200
    assert admin_session.post(f"/api/v1/users/{uid}/active", json={"active": True}).status_code == 200
    # La réinitialisation ne CHOISIT pas un mot de passe : elle renvoie un lien.
    reset = admin_session.post(f"/api/v1/users/{uid}/reset-password", json={})
    assert reset.status_code == 200
    lien = reset.get_json()["invitation"]["lien"]
    assert "/invitation/" in lien

    # C'est la personne qui définit le sien, et il lui ouvre la session.
    invite = app.test_client()
    jeton = lien.rsplit("/", 1)[-1]
    assert invite.post(
        f"/invitation/{jeton}",
        data={"password": "nouveaupass1", "confirm": "nouveaupass1"},
    ).status_code in (302, 303)
    admin_session.get("/logout")
    assert admin_session.post(
        "/login", data={"email": "op@medicofi.fr", "password": "nouveaupass1"}
    ).status_code in (302, 303)
    admin_session.get("/logout")
    admin_session.post(
        "/login", data={"email": TestConfig.ADMIN_EMAIL, "password": TestConfig.ADMIN_PASSWORD}
    )

    # Suppression.
    assert admin_session.delete(f"/api/v1/users/{uid}").status_code == 200
    assert all(u["id"] != uid for u in admin_session.get("/api/v1/users").get_json())

    # Audit complet.
    actions = [e["action"] for e in admin_session.get("/api/v1/audit?limit=100").get_json()]
    for a in ("user.create", "user.role", "user.active", "user.password_reset", "user.delete"):
        assert a in actions


def test_user_guards_last_superadmin_and_self(client, admin_session):
    """Garde-fous : pas de rétrogradation/désactivation/suppression du dernier superadmin (soi-même)."""
    me = next(u for u in admin_session.get("/api/v1/users").get_json() if u["is_self"])
    uid = me["id"]
    assert admin_session.post(f"/api/v1/users/{uid}/role", json={"role": "viewer"}).status_code == 409
    assert admin_session.post(f"/api/v1/users/{uid}/active", json={"active": False}).status_code == 409
    assert admin_session.delete(f"/api/v1/users/{uid}").status_code == 409


# --------------------------------------------------------------------------
# Durcissement : en-têtes de sécurité + anti-bruteforce du login
# --------------------------------------------------------------------------
def test_security_headers_present(client):
    """Les en-têtes de sécurité de base sont posés sur toute réponse."""
    resp = client.get("/login")
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "DENY"
    assert "Referrer-Policy" in resp.headers
    assert "Permissions-Policy" in resp.headers
    # En HTTP (pile de test), pas de HSTS.
    assert "Strict-Transport-Security" not in resp.headers


def test_login_bruteforce_rate_limited(client):
    """Après trop d'échecs de connexion, l'IP est temporairement bloquée (429)."""
    from app import web

    # Les 10 premières tentatives erronées renvoient 401.
    for _ in range(web._LOGIN_MAX_FAILURES):
        r = client.post("/login", data={"email": "admin@test.local", "password": "faux"})
        assert r.status_code == 401

    # La suivante est bloquée (429), MÊME avec le bon mot de passe.
    blocked = client.post(
        "/login",
        data={"email": TestConfig.ADMIN_EMAIL, "password": TestConfig.ADMIN_PASSWORD},
    )
    assert blocked.status_code == 429

    # L'audit conserve les échecs et le blocage.
    web._login_failures.clear()
    actions = []
    # On se connecte proprement pour lire l'audit.
    client.post("/login", data={"email": TestConfig.ADMIN_EMAIL, "password": TestConfig.ADMIN_PASSWORD})
    actions = [e["action"] for e in client.get("/api/v1/audit?limit=100").get_json()]
    assert "login.fail" in actions
    assert "login.blocked" in actions


def test_login_success_clears_failures(client):
    """Une connexion réussie réinitialise le compteur d'échecs de l'IP."""
    from app import web

    for _ in range(3):
        client.post("/login", data={"email": "admin@test.local", "password": "faux"})
    assert web._login_failures.get("127.0.0.1")  # des échecs ont bien été comptés
    client.post(
        "/login",
        data={"email": TestConfig.ADMIN_EMAIL, "password": TestConfig.ADMIN_PASSWORD},
    )
    assert "127.0.0.1" not in web._login_failures


# --------------------------------------------------------------------------
# Fiche poste : la zone de travail admin est visible pour admin ET superadmin
# (non-régression : superadmin doit hériter des pouvoirs admin côté UI)
# --------------------------------------------------------------------------
def test_agent_detail_workzone_visible_for_superadmin(client, admin_session):
    """Le superadmin voit le bureau à distance / terminal / commande sur la fiche poste."""
    agent_id, _ = _enroll(client, "MACHINE-WZ")
    html = admin_session.get(f"/agents/{agent_id}").get_data(as_text=True)
    for marker in ("remote-start", "terminal-open", "cmd-run", "qa-lock", "workzone",
                   "script-groups", "proc-load", "tab-processes", "tab-activity", "act-feed", "act-filter"):
        assert marker in html, f"marqueur zone de travail manquant : {marker}"


def test_agent_detail_workzone_hidden_for_viewer(app, client, admin_session):
    """Un viewer (lecture seule) ne voit PAS la zone de travail admin."""
    agent_id, _ = _enroll(client, "MACHINE-WZ2")
    _invite_and_activate(admin_session, app, "vv@medicofi.fr", "viewerpass1", "viewer")
    admin_session.get("/logout")
    admin_session.post("/login", data={"email": "vv@medicofi.fr", "password": "viewerpass1"})
    html = admin_session.get(f"/agents/{agent_id}").get_data(as_text=True)
    assert "remote-start" not in html
    assert "terminal-open" not in html


# --------------------------------------------------------------------------
# Heartbeat : rafraîchit les métadonnées du poste (os_version, agent_version)
# --------------------------------------------------------------------------
def test_heartbeat_refreshes_metadata(client, admin_session):
    """Un heartbeat portant os_version/agent_version met à jour la fiche poste
    sans ré-enrôlement (ex. correction Windows 10 → 11)."""
    agent_id, token = _enroll(client, "MACHINE-OSREFRESH")

    r = client.post(
        f"/api/v1/agents/{agent_id}/heartbeat",
        json={
            "metrics": {"cpu_pct": 5, "ram_used_pct": 40},
            "os_version": "Windows 11 Professional 26220",
            "agent_version": "1.2.3",
        },
        headers=_auth(token),
    )
    assert r.status_code == 200

    detail = admin_session.get(f"/api/v1/agents/{agent_id}").get_json()
    assert detail["os_version"] == "Windows 11 Professional 26220"
    assert detail["agent_version"] == "1.2.3"


# --------------------------------------------------------------------------
# Bibliothèque de scripts 1-clic (GET /api/v1/scripts)
# --------------------------------------------------------------------------
def test_scripts_catalog_admin(client, admin_session):
    """Le catalogue de scripts est servi à l'admin avec la structure attendue."""
    resp = admin_session.get("/api/v1/scripts")
    assert resp.status_code == 200
    rows = resp.get_json()
    assert len(rows) >= 10
    sample = rows[0]
    for key in ("key", "label", "category", "shell", "command_text", "danger", "timeout"):
        assert key in sample
    # Tous les shells sont valides et les clés uniques.
    assert all(r["shell"] in ("powershell", "cmd") for r in rows)
    assert len({r["key"] for r in rows}) == len(rows)


def test_scripts_catalog_requires_admin(client):
    """Sans session admin, le catalogue est refusé (401 sans session)."""
    resp = client.get("/api/v1/scripts", headers={"Accept": "application/json"})
    assert resp.status_code == 401


# --------------------------------------------------------------------------
# Étiquettes (POST /api/v1/agents/<id>/tags)
# --------------------------------------------------------------------------
def test_set_agent_tags_normalizes(client, admin_session):
    """Les étiquettes sont normalisées (trim, dédoublonnage insensible à la casse)."""
    agent_id, _ = _enroll(client, "MACHINE-TAGS")
    r = admin_session.post(
        f"/api/v1/agents/{agent_id}/tags",
        json={"tags": ["  Compta ", "compta", "Accueil", ""]},
    )
    assert r.status_code == 200
    assert r.get_json()["tags"] == ["Compta", "Accueil"]

    agents = admin_session.get("/api/v1/agents").get_json()
    a = next(x for x in agents if x["id"] == agent_id)
    assert a["tags"] == ["Compta", "Accueil"]


# --------------------------------------------------------------------------
# Actions groupées (POST /api/v1/agents/bulk)
# --------------------------------------------------------------------------
def test_bulk_quick_action(client, admin_session):
    """Une action rapide groupée crée une commande par poste."""
    a1, t1 = _enroll(client, "MACHINE-BULK-1")
    a2, t2 = _enroll(client, "MACHINE-BULK-2")
    r = admin_session.post(
        "/api/v1/agents/bulk",
        json={"agent_ids": [a1, a2], "kind": "quick", "action": "lock"},
    )
    assert r.status_code == 201, r.get_data(as_text=True)
    assert r.get_json()["count"] == 2

    cmds1 = client.get(f"/api/v1/agents/{a1}/commands", headers=_auth(t1)).get_json()["commands"]
    assert len(cmds1) == 1 and cmds1[0]["shell"] == "cmd"


def test_bulk_command_and_validation(client, admin_session):
    """Validation du bulk + création d'une commande groupée."""
    a1, _ = _enroll(client, "MACHINE-BULK-3")
    assert admin_session.post(
        "/api/v1/agents/bulk", json={"agent_ids": [], "kind": "quick", "action": "lock"}
    ).status_code == 400
    assert admin_session.post(
        "/api/v1/agents/bulk", json={"agent_ids": [a1], "kind": "bogus"}
    ).status_code == 400
    assert admin_session.post(
        "/api/v1/agents/bulk",
        json={"agent_ids": [a1], "kind": "command", "shell": "bash", "command_text": "x"},
    ).status_code == 400
    ok = admin_session.post(
        "/api/v1/agents/bulk",
        json={"agent_ids": [a1], "kind": "command", "shell": "powershell", "command_text": "Get-Date"},
    )
    assert ok.status_code == 201 and ok.get_json()["count"] == 1


def test_bulk_requires_admin(client):
    """Le bulk sans session est refusé (401)."""
    assert client.post(
        "/api/v1/agents/bulk",
        json={"agent_ids": ["x"], "kind": "quick", "action": "lock"},
        headers={"Accept": "application/json"},
    ).status_code == 401


# ==========================================================================
# Déploiement & mises à jour : releases, auto-update, liens d'installation
# ==========================================================================
import io  # noqa: E402
import zipfile  # noqa: E402


def _make_agent_zip(version="1.1.0"):
    """Construit un faux paquet onedir en mémoire (version.txt + exe factice)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("truesight-agent/version.txt", version)
        zf.writestr("truesight-agent/truesight-agent.exe", b"MZ-fake-exe")
        zf.writestr("truesight-agent/_internal/base_library.zip", b"x")
    buf.seek(0)
    return buf


def _invite_and_activate(admin_session, app, email, password, role="viewer"):
    """Crée un compte PAR INVITATION et lui donne son mot de passe.

    Depuis le passage à l'invitation, un compte naît sans mot de passe : c'est
    la personne qui choisit le sien via un lien à usage unique. Les tests de
    permissions ont besoin d'un compte RÉELLEMENT utilisable : ce helper
    déroule donc le parcours complet, comme le ferait un humain.
    """
    nom = email.split("@")[0]
    resp = admin_session.post(
        "/api/v1/users", json={"email": email, "name": nom, "role": role}
    )
    assert resp.status_code == 201, resp.get_data(as_text=True)
    lien = resp.get_json()["invitation"]["lien"]
    jeton = lien.rsplit("/", 1)[-1]

    invite = app.test_client()
    r = invite.post(
        f"/invitation/{jeton}", data={"password": password, "confirm": password}
    )
    assert r.status_code in (302, 303), r.get_data(as_text=True)
    return resp.get_json()["id"]


def _new_session(app, email, password):
    """Ouvre une session fraîche pour un compte donné (client dédié)."""
    c = app.test_client()
    r = c.post("/login", data={"email": email, "password": password})
    assert r.status_code in (302, 303), r.get_data(as_text=True)
    return c


def _publish_release(admin_session, version="1.1.0", make_current=True):
    return admin_session.post(
        "/api/v1/agent-releases",
        data={
            "file": (_make_agent_zip(version), f"truesight-agent-{version}.zip"),
            "make_current": "true" if make_current else "false",
            "notes": "test",
        },
        content_type="multipart/form-data",
    )


def test_version_compare():
    """Comparaison de versions : logique d'annonce d'auto-update."""
    from app.releases import parse_version, version_gt

    assert parse_version("1.2.3") == (1, 2, 3)
    assert parse_version("v1.2.3") == (1, 2, 3)
    assert parse_version("nope") is None
    assert version_gt("1.1.0", "1.0.9") is True
    assert version_gt("1.0.0", "1.0.0") is False
    assert version_gt("1.0.0", None) is True       # agent inconnu → MAJ
    assert version_gt("bad", "1.0.0") is False      # release douteuse → pas de MAJ


def test_publish_release_and_current(app, admin_session, tmp_path):
    """Le superadmin publie un paquet ; il devient la version courante."""
    app.config["AGENT_RELEASE_DIR"] = str(tmp_path)
    r = _publish_release(admin_session, "1.1.0")
    assert r.status_code == 201, r.get_data(as_text=True)
    assert r.get_json()["version"] == "1.1.0" and r.get_json()["is_current"] is True

    rows = admin_session.get("/api/v1/agent-releases").get_json()
    assert len(rows) == 1 and rows[0]["is_current"] is True
    # Le fichier a bien été écrit sur le disque.
    assert (tmp_path / "truesight-agent-1.1.0.zip").is_file()


def test_publish_requires_superadmin(app, client, admin_session, tmp_path):
    """Un admin (non superadmin) ne peut PAS publier de paquet (403) mais peut lister."""
    app.config["AGENT_RELEASE_DIR"] = str(tmp_path)
    _invite_and_activate(admin_session, app, "adm@medicofi.fr", "adminpass1", "admin")
    adm = _new_session(app, "adm@medicofi.fr", "adminpass1")
    assert adm.get("/api/v1/agent-releases").status_code == 200  # lecture OK (admin)
    r = adm.post(
        "/api/v1/agent-releases",
        data={"file": (_make_agent_zip(), "x.zip")},
        content_type="multipart/form-data",
    )
    assert r.status_code == 403


def _enroll_raw(client, machine_id, hostname, hardware_id=None):
    """Enrôlement brut : renvoie la réponse (pour tester les cas de collision)."""
    body = {
        "enrollment_token": TestConfig.ENROLLMENT_TOKEN,
        "machine_id": machine_id,
        "hostname": hostname,
        "os_version": "Windows 11 Pro 26100",
        "agent_version": "1.4.8",
    }
    if hardware_id:
        body["hardware_id"] = hardware_id
    return client.post("/api/v1/enroll", json=body)


def test_clones_sharing_machine_guid_get_distinct_records(client):
    """Deux postes CLONÉS (même MachineGuid, matériel différent) ne se volent plus le jeton.

    Sans empreinte matérielle, le second enrôlement récupérait l'enregistrement
    du premier et faisait tourner son jeton : chacun invalidait l'autre, boucle
    de 401 sans fin (constaté sur deux postes réels, 1702 enrôlements en 24 h).
    """
    guid = "a4d88cf6-57e6-4a78-8ffe-cad551c2e3d8"  # MachineGuid dupliqué par le clonage
    a = _enroll_raw(client, guid, "POSTE-A", hardware_id="UUID-MATERIEL-A")
    b = _enroll_raw(client, guid, "POSTE-B", hardware_id="UUID-MATERIEL-B")
    assert a.status_code == 200 and b.status_code == 200
    id_a, tok_a = a.get_json()["agent_id"], a.get_json()["agent_token"]
    id_b, tok_b = b.get_json()["agent_id"], b.get_json()["agent_token"]

    # Enregistrements distincts...
    assert id_a != id_b
    # ...et SURTOUT : le jeton du premier reste valide après l'arrivée du second.
    r_a = client.post(f"/api/v1/agents/{id_a}/heartbeat",
                      json={"metrics": {"cpu_pct": 1}}, headers=_auth(tok_a))
    r_b = client.post(f"/api/v1/agents/{id_b}/heartbeat",
                      json={"metrics": {"cpu_pct": 2}}, headers=_auth(tok_b))
    assert r_a.status_code == 200, "le poste A a perdu son jeton : la boucle de 401 revient"
    assert r_b.status_code == 200


def test_clone_can_reenroll_repeatedly(client):
    """Un poste cloné doit pouvoir se RÉENRÔLER, pas seulement s'enrôler une fois.

    Régression : son enregistrement est stocké sous un ``machine_id`` dérivé ; si
    la recherche ne regarde que le MachineGuid nu, on tente de le recréer et la
    contrainte UNIQUE explose (IntegrityError, HTTP 500) au deuxième enrôlement.
    """
    guid = "beef0000-0000-0000-0000-000000000001"
    _enroll_raw(client, guid, "CLONE-PREMIER", hardware_id="UUID-P")
    second = _enroll_raw(client, guid, "CLONE-SECOND", hardware_id="UUID-S")
    assert second.status_code == 200
    again = _enroll_raw(client, guid, "CLONE-SECOND", hardware_id="UUID-S")
    assert again.status_code == 200, again.get_data(as_text=True)
    assert again.get_json()["agent_id"] == second.get_json()["agent_id"]


def test_same_machine_reenrolls_in_place(client):
    """Le MÊME poste (même empreinte) garde son enregistrement, jeton simplement renouvelé."""
    guid = "11111111-2222-3333-4444-555555555555"
    first = _enroll_raw(client, guid, "POSTE-X", hardware_id="UUID-X")
    second = _enroll_raw(client, guid, "POSTE-X", hardware_id="UUID-X")
    assert first.get_json()["agent_id"] == second.get_json()["agent_id"]
    # Rotation : l'ancien jeton ne vaut plus rien.
    old = first.get_json()["agent_token"]
    r = client.post(f"/api/v1/agents/{first.get_json()['agent_id']}/heartbeat",
                    json={"metrics": {"cpu_pct": 1}}, headers=_auth(old))
    assert r.status_code == 401


def test_renamed_machine_keeps_its_record(client):
    """Un poste RENOMMÉ garde son enregistrement : c'est l'empreinte qui l'identifie.

    Distinction essentielle avec le cas cloné : ici le matériel est le même, donc
    on ne doit PAS créer de doublon (sinon chaque renommage polluerait le parc).
    """
    guid = "66666666-7777-8888-9999-000000000000"
    before = _enroll_raw(client, guid, "ANCIEN-NOM", hardware_id="UUID-STABLE")
    after = _enroll_raw(client, guid, "NOUVEAU-NOM", hardware_id="UUID-STABLE")
    assert before.get_json()["agent_id"] == after.get_json()["agent_id"]
    agents = client.get("/api/v1/agents")  # non authentifié : on vérifie juste l'absence de doublon
    assert agents.status_code in (401, 403)


def test_legacy_agent_without_fingerprint_adopts_it(client):
    """Un poste enrôlé AVANT l'empreinte l'adopte à son réenrôlement, sans doublon."""
    guid = "abcdef01-0000-0000-0000-000000000001"
    legacy = _enroll_raw(client, guid, "POSTE-ANCIEN")  # aucune empreinte
    assert legacy.status_code == 200
    upgraded = _enroll_raw(client, guid, "POSTE-ANCIEN", hardware_id="UUID-ADOPTE")
    assert upgraded.get_json()["agent_id"] == legacy.get_json()["agent_id"]

    # Une AUTRE machine au même MachineGuid obtient alors bien un enregistrement à part.
    other = _enroll_raw(client, guid, "POSTE-CLONE", hardware_id="UUID-AUTRE")
    assert other.get_json()["agent_id"] != legacy.get_json()["agent_id"]


def test_agent_without_fingerprint_cannot_steal_an_identified_record(client):
    """Un poste SANS empreinte (WMI hors service) ne vole pas le jeton d'un voisin.

    Cas réel : un lot de machines clonées partage le MachineGuid ; sur l'une
    d'elles WMI est cassé, donc elle n'envoie aucune empreinte. Sans cette règle
    elle reprenait l'enregistrement d'un voisin déjà identifié et la boucle de
    401 repartait de plus belle.
    """
    guid = "cafe0000-0000-0000-0000-000000000001"
    identified = _enroll_raw(client, guid, "POSTE-IDENTIFIE", hardware_id="UUID-CONNU")
    id_ok, tok_ok = identified.get_json()["agent_id"], identified.get_json()["agent_token"]

    # Même MachineGuid, aucune empreinte, nom d'hôte différent.
    blind = _enroll_raw(client, guid, "POSTE-SANS-WMI")
    assert blind.status_code == 200
    assert blind.get_json()["agent_id"] != id_ok

    # Le jeton du poste identifié reste valide : personne ne le lui a pris.
    r = client.post(f"/api/v1/agents/{id_ok}/heartbeat",
                    json={"metrics": {"cpu_pct": 1}}, headers=_auth(tok_ok))
    assert r.status_code == 200


def test_blind_agent_keeps_one_stable_record(client):
    """Le poste sans empreinte garde LE MÊME enregistrement à chaque enrôlement.

    Le discriminant de repli est le nom d'hôte : sans lui, chaque réenrôlement
    créerait un enregistrement de plus et le parc gonflerait indéfiniment.
    """
    guid = "cafe0000-0000-0000-0000-000000000002"
    _enroll_raw(client, guid, "PREMIER", hardware_id="UUID-PREMIER")
    a = _enroll_raw(client, guid, "AVEUGLE")
    b = _enroll_raw(client, guid, "AVEUGLE")
    assert a.get_json()["agent_id"] == b.get_json()["agent_id"]


def test_enroll_without_fingerprint_unchanged(client):
    """Sans empreinte des deux côtés : comportement historique strictement identique."""
    guid = "abcdef01-0000-0000-0000-000000000002"
    first = _enroll_raw(client, guid, "POSTE-LEGACY-1")
    second = _enroll_raw(client, guid, "POSTE-LEGACY-2")
    assert first.get_json()["agent_id"] == second.get_json()["agent_id"]


def test_heartbeat_advertises_update(app, client, admin_session, tmp_path):
    """Le heartbeat annonce agent_update pour un agent plus ancien, pas pour un à jour."""
    app.config["AGENT_RELEASE_DIR"] = str(tmp_path)
    _publish_release(admin_session, "1.1.0")

    agent_id, token = _enroll(client, "MACHINE-UPD")  # agent_version 1.0.0
    r = client.post(
        f"/api/v1/agents/{agent_id}/heartbeat",
        json={"metrics": {"cpu_pct": 1}, "agent_version": "1.0.0"},
        headers=_auth(token),
    )
    upd = r.get_json()["agent_update"]
    assert upd and upd["version"] == "1.1.0"
    assert upd["url"].endswith(f"/api/v1/agents/{agent_id}/package")
    assert len(upd["sha256"]) == 64

    # Agent déjà à jour → pas d'annonce.
    r2 = client.post(
        f"/api/v1/agents/{agent_id}/heartbeat",
        json={"metrics": {"cpu_pct": 1}, "agent_version": "1.1.0"},
        headers=_auth(token),
    )
    assert r2.get_json()["agent_update"] is None


def _force_session_state(app, session_id, status, age_seconds=0):
    """Force le statut (et l'ancienneté) d'une session distante, en base."""
    import uuid as _u
    from datetime import timedelta as _td

    from app.models import RemoteSession, utcnow

    with app.app_context():
        sess = db.session.get(RemoteSession, _u.UUID(str(session_id)))
        sess.status = status
        if age_seconds:
            sess.requested_at = utcnow() - _td(seconds=age_seconds)
        db.session.commit()


def test_update_not_advertised_during_remote_session(app, client, admin_session, tmp_path):
    """Aucune annonce de MAJ pendant une prise en main : la bascule tuerait la session.

    Le script de mise à jour de l'agent tue tous les process ``truesight-agent.exe``,
    dont le helper qui porte la session : la prise en main serait coupée net.
    """
    app.config["AGENT_RELEASE_DIR"] = str(tmp_path)
    _publish_release(admin_session, "1.1.0")
    agent_id, token = _enroll(client, "MACHINE-LIVE")

    def _heartbeat():
        return client.post(
            f"/api/v1/agents/{agent_id}/heartbeat",
            json={"metrics": {"cpu_pct": 1}, "agent_version": "1.0.0"},
            headers=_auth(token),
        ).get_json()["agent_update"]

    # Sans session : la MAJ est annoncée normalement.
    assert _heartbeat()["version"] == "1.1.0"

    # Session demandée (appariement en cours) → on diffère.
    created = admin_session.post(f"/api/v1/agents/{agent_id}/remote-session")
    session_id = created.get_json()["session_id"]
    assert _heartbeat() is None

    # Session active (prise en main en cours) → on diffère toujours.
    _force_session_state(app, session_id, "active")
    assert _heartbeat() is None

    # Session terminée → la MAJ repart au battement suivant.
    _force_session_state(app, session_id, "ended")
    assert _heartbeat()["version"] == "1.1.0"


def test_stale_active_session_does_not_freeze_updates(app, client, admin_session, tmp_path):
    """Une session « active » ORPHELINE (relais tombé) ne gèle pas les MAJ du poste."""
    app.config["AGENT_RELEASE_DIR"] = str(tmp_path)
    _publish_release(admin_session, "1.1.0")
    agent_id, token = _enroll(client, "MACHINE-STALE")

    created = admin_session.post(f"/api/v1/agents/{agent_id}/remote-session")
    session_id = created.get_json()["session_id"]

    # Restée « active » au-delà du garde-fou (1 h) : on ne la croit plus.
    from app.api_agent import LIVE_SESSION_MAX_SECONDS

    _force_session_state(app, session_id, "active", age_seconds=LIVE_SESSION_MAX_SECONDS + 60)
    r = client.post(
        f"/api/v1/agents/{agent_id}/heartbeat",
        json={"metrics": {"cpu_pct": 1}, "agent_version": "1.0.0"},
        headers=_auth(token),
    )
    assert r.get_json()["agent_update"]["version"] == "1.1.0"


def test_update_deferred_only_for_the_agent_in_session(app, client, admin_session, tmp_path):
    """La garde est PAR AGENT : le voisin continue de recevoir ses mises à jour."""
    app.config["AGENT_RELEASE_DIR"] = str(tmp_path)
    _publish_release(admin_session, "1.1.0")
    busy_id, busy_token = _enroll(client, "MACHINE-BUSY")
    idle_id, idle_token = _enroll(client, "MACHINE-IDLE")

    created = admin_session.post(f"/api/v1/agents/{busy_id}/remote-session")
    _force_session_state(app, created.get_json()["session_id"], "active")

    busy = client.post(
        f"/api/v1/agents/{busy_id}/heartbeat",
        json={"metrics": {"cpu_pct": 1}, "agent_version": "1.0.0"},
        headers=_auth(busy_token),
    )
    idle = client.post(
        f"/api/v1/agents/{idle_id}/heartbeat",
        json={"metrics": {"cpu_pct": 1}, "agent_version": "1.0.0"},
        headers=_auth(idle_token),
    )
    assert busy.get_json()["agent_update"] is None
    assert idle.get_json()["agent_update"]["version"] == "1.1.0"


def test_auto_update_can_be_disabled(app, client, admin_session, tmp_path):
    """AGENT_AUTO_UPDATE_ENABLED=False gèle le parc (jamais d'annonce)."""
    app.config["AGENT_RELEASE_DIR"] = str(tmp_path)
    app.config["AGENT_AUTO_UPDATE_ENABLED"] = False
    _publish_release(admin_session, "1.1.0")
    agent_id, token = _enroll(client, "MACHINE-NOUPD")
    r = client.post(
        f"/api/v1/agents/{agent_id}/heartbeat",
        json={"metrics": {"cpu_pct": 1}, "agent_version": "1.0.0"},
        headers=_auth(token),
    )
    assert r.get_json()["agent_update"] is None


def test_agent_package_download(app, client, admin_session, tmp_path):
    """L'agent télécharge le paquet courant avec son Bearer."""
    app.config["AGENT_RELEASE_DIR"] = str(tmp_path)
    _publish_release(admin_session, "1.1.0")
    agent_id, token = _enroll(client, "MACHINE-PKG")
    r = client.get(f"/api/v1/agents/{agent_id}/package", headers=_auth(token))
    assert r.status_code == 200
    assert r.mimetype == "application/zip"
    assert len(r.get_data()) > 0
    # Sans Bearer : refusé.
    assert client.get(f"/api/v1/agents/{agent_id}/package").status_code == 401


def test_install_token_and_bootstrap(app, client, admin_session, tmp_path):
    """Génération d'un lien d'installation + script bootstrap + config gardée par jeton."""
    app.config["AGENT_RELEASE_DIR"] = str(tmp_path)
    _publish_release(admin_session, "1.1.0")

    r = admin_session.post("/api/v1/install-tokens", json={"label": "compta", "ttl_days": 7})
    assert r.status_code == 201, r.get_data(as_text=True)
    data = r.get_json()
    token = data["token"]
    assert "iwr" in data["one_liner"] and token in data["one_liner"]

    # Le script bootstrap embarque le jeton et le service.
    ps = client.get(f"/install.ps1?t={token}")
    assert ps.status_code == 200
    body = ps.get_data(as_text=True)
    assert token in body and "TrueSightAgent" in body

    # Le config.ini sert l'URL serveur + l'enrollment_token.
    cfg = client.get(f"/api/v1/install/{token}/config")
    assert cfg.status_code == 200
    cfg_text = cfg.get_data(as_text=True)
    assert "enrollment_token = test-enrollment-token" in cfg_text
    assert "[server]" in cfg_text and "verify_tls = true" in cfg_text

    # Le paquet est servi contre le jeton d'installation.
    pkg = client.get(f"/api/v1/install/{token}/package")
    assert pkg.status_code == 200 and pkg.mimetype == "application/zip"

    # Le compteur d'usage a été incrémenté par la récupération de config.
    tokens = admin_session.get("/api/v1/install-tokens").get_json()
    assert tokens[0]["use_count"] >= 1


def test_install_token_invalid_and_revoke(app, client, admin_session, tmp_path):
    """Jeton invalide → script d'erreur clair / 403 ; révocation effective."""
    app.config["AGENT_RELEASE_DIR"] = str(tmp_path)
    # Jeton bidon : script renvoyé (200) mais inactif, et endpoints gardés en 403.
    bad = client.get("/install.ps1?t=nope")
    assert bad.status_code == 200 and "invalide" in bad.get_data(as_text=True)
    assert client.get("/api/v1/install/nope/config").status_code == 403

    r = admin_session.post("/api/v1/install-tokens", json={})
    token = r.get_json()["token"]
    tid = r.get_json()["id"]
    assert client.get(f"/api/v1/install/{token}/config").status_code == 200

    assert admin_session.delete(f"/api/v1/install-tokens/{tid}").status_code == 200
    assert client.get(f"/api/v1/install/{token}/config").status_code == 403
    assert "invalide" in client.get(f"/install.ps1?t={token}").get_data(as_text=True)


def test_install_script_force_kills_and_retries(client, admin_session):
    """Le bootstrap force la fin des processus agent (taskkill /F /T) et re-essaie
    la copie — garde-fou contre « le fichier est en cours d'utilisation »."""
    token = admin_session.post("/api/v1/install-tokens", json={}).get_json()["token"]
    body = client.get(f"/install.ps1?t={token}").get_data(as_text=True)
    assert 'taskkill.exe /F /T /IM "truesight-agent.exe"' in body
    assert "Stop-AllAgent" in body
    assert "for ($attempt = 1; $attempt -le 5" in body  # boucle de re-essai de copie


def test_install_token_permissions(app, client, admin_session):
    """Création de lien : admin OK, viewer refusé (403)."""
    _invite_and_activate(admin_session, app, "adm2@medicofi.fr", "adminpass1", "admin")
    _invite_and_activate(admin_session, app, "vw2@medicofi.fr", "viewerpass1", "viewer")
    adm = _new_session(app, "adm2@medicofi.fr", "adminpass1")
    vw = _new_session(app, "vw2@medicofi.fr", "viewerpass1")

    assert adm.post("/api/v1/install-tokens", json={}).status_code == 201
    assert vw.post("/api/v1/install-tokens", json={}).status_code == 403
    assert vw.get("/api/v1/agent-releases", headers={"Accept": "application/json"}).status_code == 403


def test_enrollment_token_superadmin_only(app, client, admin_session):
    """Le jeton d'enrôlement n'est lisible que par le super-administrateur."""
    r = admin_session.get("/api/v1/enrollment-token")
    assert r.status_code == 200
    assert r.get_json()["token"] == TestConfig.ENROLLMENT_TOKEN

    _invite_and_activate(admin_session, app, "adm3@medicofi.fr", "adminpass1", "admin")
    adm = _new_session(app, "adm3@medicofi.fr", "adminpass1")
    assert adm.get("/api/v1/enrollment-token", headers={"Accept": "application/json"}).status_code == 403


# ==========================================================================
# Socle : emplacements (sites), nom convivial, santé, vue d'ensemble
# ==========================================================================
def test_sites_crud_and_assign(client, admin_session):
    """Création/affectation/renommage/suppression d'emplacement + filtre ?site."""
    a, _ = _enroll(client, "MACHINE-SITE-1")
    r = admin_session.post("/api/v1/sites", json={"name": "Madagascar", "color": "#34e2b0"})
    assert r.status_code == 201, r.get_data(as_text=True)
    sid = r.get_json()["id"]
    # Nom en double (insensible à la casse) → 409.
    assert admin_session.post("/api/v1/sites", json={"name": "madagascar"}).status_code == 409

    assert admin_session.post(f"/api/v1/agents/{a}/site", json={"site_id": sid}).status_code == 200
    sites = admin_session.get("/api/v1/sites").get_json()
    mada = next(s for s in sites if s["id"] == sid)
    assert mada["total"] == 1

    ag = admin_session.get(f"/api/v1/agents/{a}").get_json()
    assert ag["site_id"] == sid and ag["site_name"] == "Madagascar"

    flt = admin_session.get(f"/api/v1/agents?site={sid}").get_json()
    assert len(flt) == 1 and flt[0]["id"] == a
    assert admin_session.get("/api/v1/agents?site=none").get_json() == []

    assert admin_session.patch(f"/api/v1/sites/{sid}", json={"name": "Mada"}).status_code == 200
    assert admin_session.delete(f"/api/v1/sites/{sid}").status_code == 200
    # L'agent redevient non assigné après suppression du site.
    assert admin_session.get(f"/api/v1/agents/{a}").get_json()["site_id"] is None


def test_agent_rename(client, admin_session):
    """Nom convivial : défini puis effacé (retour au hostname)."""
    a, _ = _enroll(client, "MACHINE-NAME-1")
    r = admin_session.post(f"/api/v1/agents/{a}/name", json={"name": "Accueil-PC1"})
    assert r.status_code == 200 and r.get_json()["name"] == "Accueil-PC1"
    ag = admin_session.get(f"/api/v1/agents/{a}").get_json()
    assert ag["display_name"] == "Accueil-PC1" and ag["name"] == "Accueil-PC1"

    admin_session.post(f"/api/v1/agents/{a}/name", json={"name": ""})
    ag = admin_session.get(f"/api/v1/agents/{a}").get_json()
    assert ag["display_name"] is None and ag["name"] == ag["hostname"]


def test_bulk_site_assign(client, admin_session):
    """Affectation groupée à un emplacement + désaffectation."""
    a1, _ = _enroll(client, "M-BS-1")
    a2, _ = _enroll(client, "M-BS-2")
    sid = admin_session.post("/api/v1/sites", json={"name": "Tunisie"}).get_json()["id"]
    r = admin_session.post("/api/v1/agents/bulk-site", json={"agent_ids": [a1, a2], "site_id": sid})
    assert r.status_code == 200 and r.get_json()["count"] == 2
    assert admin_session.post(
        "/api/v1/agents/bulk-site", json={"agent_ids": [a1], "site_id": None}
    ).status_code == 200


def test_delete_agent(client, admin_session):
    """Suppression d'un poste : 404 ensuite + absent de la liste."""
    a, t = _enroll(client, "MACHINE-DEL")
    client.post(f"/api/v1/agents/{a}/heartbeat", json={"metrics": {"cpu_pct": 5}}, headers=_auth(t))
    assert admin_session.delete(f"/api/v1/agents/{a}").status_code == 200
    assert admin_session.get(f"/api/v1/agents/{a}").status_code == 404
    assert all(x["id"] != a for x in admin_session.get("/api/v1/agents").get_json())


def test_overview_and_health(client, admin_session):
    """Vue d'ensemble : un poste hors ligne = inconnu ; après heartbeat = sain."""
    a, t = _enroll(client, "MACHINE-OV")
    ov = admin_session.get("/api/v1/overview").get_json()
    assert ov["total"] == 1 and ov["health"]["unknown"] == 1

    client.post(
        f"/api/v1/agents/{a}/heartbeat",
        json={"metrics": {"cpu_pct": 5, "ram_used_pct": 30}}, headers=_auth(t),
    )
    ov = admin_session.get("/api/v1/overview").get_json()
    assert ov["online"] == 1 and ov["health"]["healthy"] == 1 and ov["healthy_pct"] == 100.0
    for key in ("problems", "sites", "active_alerts", "updates_available"):
        assert key in ov

    ag = admin_session.get("/api/v1/agents").get_json()[0]
    assert ag["health"] == "healthy" and "name" in ag


def test_every_alert_type_has_labels(app):
    """Chaque type de règle d'alerte a son libellé FR (sinon « service_down » brut s'affiche)."""
    from types import SimpleNamespace

    from app.health import _REASON_LABELS, PROBLEM_LABELS, agent_health
    from app.models import AlertRule, utcnow

    with app.app_context():
        types = {r.type for r in db.session.query(AlertRule).all()}
    assert "service_down" in types
    for t in types:
        assert t in PROBLEM_LABELS and t in _REASON_LABELS, t

    agent = SimpleNamespace(last_seen_at=utcnow())
    status, reasons = agent_health(agent, None, {"service_down"}, {"OFFLINE_THRESHOLD_SECONDS": 300})
    assert status == "warning" and reasons == ["service arrêté"]


def test_overview_labels_service_down(app, client, admin_session):
    """Vue d'ensemble : un service arrêté est libellé « Service arrêté », pas « service_down »."""
    import uuid

    from app.models import Alert, AlertRule

    a, _ = _enroll(client, "MACHINE-SVC-LABEL")
    with app.app_context():
        rule = db.session.query(AlertRule).filter_by(type="service_down").one()
        db.session.add(Alert(rule_id=rule.id, agent_id=uuid.UUID(a), context={"services": ["Spooler"]}))
        db.session.commit()
    ov = admin_session.get("/api/v1/overview").get_json()
    svc = [p for p in ov["problems"] if p["type"] == "service_down"]
    assert svc and svc[0]["label"] == "Service arrêté" and svc[0]["count"] == 1


def test_socle_permissions(app, client, admin_session):
    """Lecture pour tous, mutations réservées aux admins."""
    a, _ = _enroll(client, "M-PERM")
    _invite_and_activate(admin_session, app, "vw3@medicofi.fr", "viewerpass1", "viewer")
    vw = _new_session(app, "vw3@medicofi.fr", "viewerpass1")
    assert vw.get("/api/v1/overview").status_code == 200
    assert vw.get("/api/v1/sites").status_code == 200
    assert vw.post("/api/v1/sites", json={"name": "X"}).status_code == 403
    assert vw.post(f"/api/v1/agents/{a}/name", json={"name": "x"}).status_code == 403
    assert vw.delete(f"/api/v1/agents/{a}").status_code == 403


def test_enroll_with_site_assigns(client, admin_session):
    """Un poste enrôlé avec un ``site`` rejoint cet emplacement (find-or-create)."""
    resp = client.post("/api/v1/enroll", json={
        "enrollment_token": TestConfig.ENROLLMENT_TOKEN,
        "machine_id": "MACHINE-SITE-ENROLL",
        "hostname": "PC", "os_version": "Windows 11", "agent_version": "1.0.0",
        "site": "Tunisie",
    })
    assert resp.status_code == 200
    aid = resp.get_json()["agent_id"]
    assert admin_session.get(f"/api/v1/agents/{aid}").get_json()["site_name"] == "Tunisie"


def test_install_token_with_site(client, admin_session):
    """Un lien d'installation lié à un site écrit ``site = ...`` dans config.ini."""
    sid = admin_session.post("/api/v1/sites", json={"name": "Direction"}).get_json()["id"]
    r = admin_session.post("/api/v1/install-tokens", json={"site_id": sid})
    assert r.status_code == 201 and r.get_json()["site_name"] == "Direction"
    token = r.get_json()["token"]
    cfg = client.get(f"/api/v1/install/{token}/config").get_data(as_text=True)
    assert "site = Direction" in cfg
    toks = admin_session.get("/api/v1/install-tokens").get_json()
    assert any(t.get("site_name") == "Direction" for t in toks)


def test_security_collection_and_health(client, admin_session):
    """Inventaire avec sécurité : stocké, reflété dans la santé + la vue d'ensemble."""
    a, t = _enroll(client, "MACHINE-SEC")
    client.post(
        f"/api/v1/agents/{a}/heartbeat",
        json={"metrics": {"cpu_pct": 3, "ram_used_pct": 20}}, headers=_auth(t),
    )
    r = client.post(
        f"/api/v1/agents/{a}/inventory",
        json={
            "hardware": {}, "software": [],
            "security": {
                "defender": {"enabled": False, "realtime": False},
                "windows_update": {"pending_count": 5, "pending_critical": 2},
            },
        },
        headers=_auth(t),
    )
    assert r.status_code == 200

    ag = admin_session.get(f"/api/v1/agents/{a}").get_json()
    assert ag["security"]["pending_updates"] == 5 and ag["security"]["defender_enabled"] is False
    assert ag["health"] == "warning"
    assert any("antivirus" in x.lower() for x in ag["health_reasons"])

    ov = admin_session.get("/api/v1/overview").get_json()
    probs = {p["type"]: p["count"] for p in ov["problems"]}
    assert probs.get("updates") == 1 and probs.get("defender") == 1

    assert len(admin_session.get("/api/v1/agents?security=updates").get_json()) == 1
    assert len(admin_session.get("/api/v1/agents?security=defender").get_json()) == 1


def test_export_agents_csv(client, admin_session):
    """Export CSV du parc : en-tête + ligne du poste, type text/csv."""
    _enroll(client, "MACHINE-CSV")
    r = admin_session.get("/api/v1/agents/export.csv")
    assert r.status_code == 200
    assert r.mimetype == "text/csv"
    assert "attachment" in r.headers.get("Content-Disposition", "")
    body = r.get_data(as_text=True)
    # La colonne Session est intercalee entre Hote et Emplacement.
    assert "Nom;Hote;Session;Emplacement" in body
    assert "PC-TEST-01" in body


# ==========================================================================
# Déploiement logiciel : installation / désinstallation silencieuse
# ==========================================================================
def _last_command_text(client, agent_id, token):
    """L'agent récupère sa commande en attente et renvoie son command_text."""
    cmds = client.get(f"/api/v1/agents/{agent_id}/commands", headers=_auth(token)).get_json()["commands"]
    assert len(cmds) == 1, cmds
    return cmds[0]["command_text"], cmds[0]["shell"]


def test_software_catalog(admin_session):
    """Le catalogue d'apps est servi à l'admin avec la structure attendue."""
    rows = admin_session.get("/api/v1/software/catalog").get_json()
    assert len(rows) >= 8
    for key in ("key", "label", "category", "winget_id"):
        assert key in rows[0]
    assert len({r["key"] for r in rows}) == len(rows)


def test_software_install_from_catalog(client, admin_session):
    """Installer depuis le catalogue crée une commande PowerShell winget pour le poste."""
    agent_id, token = _enroll(client, "MACHINE-SW-CAT")
    r = admin_session.post(
        f"/api/v1/agents/{agent_id}/software/install",
        json={"source": "catalog", "key": "chrome"},
    )
    assert r.status_code == 201, r.get_data(as_text=True)
    text, shell = _last_command_text(client, agent_id, token)
    assert shell == "powershell"
    assert "Google.Chrome" in text and "winget" in text.lower() and "--silent" in text


def test_software_install_winget_validation(client, admin_session):
    """ID winget : valide -> 201 ; injection -> 400 (refusé par le validateur)."""
    agent_id, token = _enroll(client, "MACHINE-SW-WID")
    ok = admin_session.post(
        f"/api/v1/agents/{agent_id}/software/install",
        json={"source": "winget", "winget_id": "VideoLAN.VLC"},
    )
    assert ok.status_code == 201
    bad = admin_session.post(
        f"/api/v1/agents/{agent_id}/software/install",
        json={"source": "winget", "winget_id": "VLC'; Remove-Item C:\\ -Recurse"},
    )
    assert bad.status_code == 400
    # Catalogue inconnu -> 400.
    assert admin_session.post(
        f"/api/v1/agents/{agent_id}/software/install",
        json={"source": "catalog", "key": "inexistant"},
    ).status_code == 400


def test_software_install_url_requires_https(client, admin_session):
    """URL : HTTPS .msi accepté ; HTTP refusé. MSI -> msiexec /qn."""
    agent_id, token = _enroll(client, "MACHINE-SW-URL")
    ok = admin_session.post(
        f"/api/v1/agents/{agent_id}/software/install",
        json={"source": "url", "url": "https://example.com/setup.msi"},
    )
    assert ok.status_code == 201
    text, _ = _last_command_text(client, agent_id, token)
    assert "msiexec.exe" in text and "/qn" in text
    assert admin_session.post(
        f"/api/v1/agents/{agent_id}/software/install",
        json={"source": "url", "url": "http://example.com/setup.exe"},
    ).status_code == 400


def test_software_uninstall_registry(client, admin_session):
    """Désinstallation par nom : le nom est injecté en littéral PS échappé (anti-injection)."""
    agent_id, token = _enroll(client, "MACHINE-SW-UNINST")
    r = admin_session.post(
        f"/api/v1/agents/{agent_id}/software/uninstall",
        json={"source": "registry", "name": "7-Zip 23.01 (x64)"},
    )
    assert r.status_code == 201
    text, shell = _last_command_text(client, agent_id, token)
    assert shell == "powershell"
    assert "QuietUninstallString" in text and "7-Zip 23.01 (x64)" in text
    # Nom manquant -> 400.
    assert admin_session.post(
        f"/api/v1/agents/{agent_id}/software/uninstall",
        json={"source": "registry", "name": "  "},
    ).status_code == 400


def test_software_uninstall_quote_escaping(client, admin_session):
    """Une apostrophe dans le nom est doublée (échappement littéral PowerShell)."""
    agent_id, token = _enroll(client, "MACHINE-SW-QUOTE")
    r = admin_session.post(
        f"/api/v1/agents/{agent_id}/software/uninstall",
        json={"source": "registry", "name": "L'éditeur"},
    )
    assert r.status_code == 201
    text, _ = _last_command_text(client, agent_id, token)
    # La quote simple doit être doublée -> aucune évasion possible de la chaîne.
    assert "L''" in text


def test_software_bulk_install(client, admin_session):
    """Installation groupée : une commande par poste."""
    a1, t1 = _enroll(client, "MACHINE-SW-B1")
    a2, t2 = _enroll(client, "MACHINE-SW-B2")
    r = admin_session.post(
        "/api/v1/software/bulk-install",
        json={"agent_ids": [a1, a2], "source": "catalog", "key": "7zip"},
    )
    assert r.status_code == 201 and r.get_json()["count"] == 2
    text1, _ = _last_command_text(client, a1, t1)
    assert "7zip.7zip" in text1
    # Spec invalide -> 400 global (aucune commande créée).
    assert admin_session.post(
        "/api/v1/software/bulk-install",
        json={"agent_ids": [a1], "source": "winget", "winget_id": "bad id with spaces"},
    ).status_code == 400


def test_software_requires_admin(client, app, admin_session):
    """Install/uninstall réservés aux admins (401 sans session, 403 pour un viewer)."""
    agent_id, _ = _enroll(client, "MACHINE-SW-PERM")
    # Sans session : client frais non authentifié (le fixture admin_session
    # connecte le client partagé, d'où un client dédié pour ce contrôle).
    fresh = app.test_client()
    assert fresh.post(
        f"/api/v1/agents/{agent_id}/software/install",
        json={"source": "catalog", "key": "chrome"}, headers={"Accept": "application/json"},
    ).status_code == 401
    assert fresh.get("/api/v1/software/catalog", headers={"Accept": "application/json"}).status_code == 401
    # Viewer connecté -> 403.
    _invite_and_activate(admin_session, app, "vwsw@medicofi.fr", "viewerpass1", "viewer")
    vw = _new_session(app, "vwsw@medicofi.fr", "viewerpass1")
    assert vw.post(
        f"/api/v1/agents/{agent_id}/software/install",
        json={"source": "catalog", "key": "chrome"},
    ).status_code == 403
    assert vw.get("/api/v1/software/catalog").status_code == 403


# ==========================================================================
# Comptes utilisateurs locaux : list / create / delete
# ==========================================================================
def _fetch_command_text(client, agent_id, token):
    """L'agent récupère sa commande en attente et renvoie son command_text."""
    cmds = client.get(f"/api/v1/agents/{agent_id}/commands", headers=_auth(token)).get_json()["commands"]
    assert len(cmds) == 1, cmds
    return cmds[0]["command_text"]


def test_accounts_list(client, admin_session):
    """Lister les comptes : crée une commande PowerShell Get-LocalUser."""
    aid, token = _enroll(client, "MACHINE-ACCT-LIST")
    r = admin_session.post(f"/api/v1/agents/{aid}/accounts/list", json={})
    assert r.status_code == 201, r.get_data(as_text=True)
    text = _fetch_command_text(client, aid, token)
    assert "Get-LocalUser" in text and "ConvertTo-Json" in text


def test_accounts_create_and_audit_excludes_password(client, admin_session):
    """Créer un compte admin : commande New-LocalUser + ajout au groupe ;
    le mot de passe figure dans la commande mais JAMAIS dans l'audit."""
    aid, token = _enroll(client, "MACHINE-ACCT-CREATE")
    secret = "Sup3rSecretX!"
    r = admin_session.post(
        f"/api/v1/agents/{aid}/accounts/create",
        json={"username": "techuser", "password": secret, "full_name": "Technicien", "administrator": True},
    )
    assert r.status_code == 201, r.get_data(as_text=True)
    text = _fetch_command_text(client, aid, token)
    assert "New-LocalUser" in text and "techuser" in text
    assert secret in text  # nécessaire à l'exécution sur le poste
    assert "Add-LocalGroupMember" in text  # rôle administrateur

    audit = admin_session.get("/api/v1/audit?limit=50").get_json()
    entry = next((a for a in audit if a["action"] == "account.create"), None)
    assert entry is not None
    assert entry["details"]["username"] == "techuser"
    assert entry["details"]["administrator"] is True
    assert "password" not in entry["details"]
    assert secret not in str(entry["details"])  # le secret n'est jamais journalisé


def test_accounts_create_validation(client, admin_session):
    """Nom d'utilisateur invalide (injection) et mot de passe trop court → 400."""
    aid, _ = _enroll(client, "MACHINE-ACCT-VALID")
    assert admin_session.post(
        f"/api/v1/agents/{aid}/accounts/create",
        json={"username": "bad'; rm", "password": "abcd"},
    ).status_code == 400
    assert admin_session.post(
        f"/api/v1/agents/{aid}/accounts/create",
        json={"username": "okuser", "password": "x"},
    ).status_code == 400


def test_accounts_create_quote_escaping(client, admin_session):
    """Une apostrophe dans le mot de passe est doublée (littéral PowerShell sûr)."""
    aid, token = _enroll(client, "MACHINE-ACCT-QUOTE")
    r = admin_session.post(
        f"/api/v1/agents/{aid}/accounts/create",
        json={"username": "user1", "password": "Secret'1!"},
    )
    assert r.status_code == 201
    text = _fetch_command_text(client, aid, token)
    assert "Secret''1!" in text  # quote doublée → pas d'évasion possible


def test_accounts_delete(client, admin_session):
    """Supprimer un compte (+ profil) ; nom invalide → 400."""
    aid, token = _enroll(client, "MACHINE-ACCT-DEL")
    r = admin_session.post(
        f"/api/v1/agents/{aid}/accounts/delete",
        json={"username": "olduser", "remove_profile": True},
    )
    assert r.status_code == 201
    text = _fetch_command_text(client, aid, token)
    assert "Remove-LocalUser" in text and "olduser" in text
    assert "Win32_UserProfile" in text  # suppression du profil demandée
    assert admin_session.post(
        f"/api/v1/agents/{aid}/accounts/delete",
        json={"username": "bad name!"},
    ).status_code == 400


def test_accounts_require_admin(client):
    """Sans session, les endpoints comptes sont refusés (401)."""
    aid, _ = _enroll(client, "MACHINE-ACCT-ACL")
    assert client.post(
        f"/api/v1/agents/{aid}/accounts/list", json={}, headers={"Accept": "application/json"}
    ).status_code == 401


def test_accounts_create_password_scrubbed_after_run(client, admin_session):
    """Le mot de passe (présent dans la commande pour l'exécution) est purgé du
    command_text une fois la commande exécutée par l'agent."""
    aid, token = _enroll(client, "MACHINE-ACCT-SCRUB")
    secret = "Sup3rSecretZ!"
    cid = admin_session.post(
        f"/api/v1/agents/{aid}/accounts/create",
        json={"username": "tmpz", "password": secret},
    ).get_json()["command_id"]

    # L'agent récupère la commande : le mot de passe y est (nécessaire à l'exécution).
    assert secret in _fetch_command_text(client, aid, token)

    # L'agent remonte le résultat → purge du command_text.
    res = client.post(
        f"/api/v1/commands/{cid}/result",
        json={"exit_code": 0, "stdout": "Compte cree: tmpz", "stderr": "", "duration_seconds": 1.0},
        headers=_auth(token),
    )
    assert res.status_code == 200

    after = admin_session.get(f"/api/v1/commands/{cid}").get_json()
    assert secret not in (after.get("command_text") or "")
    assert "purg" in (after.get("command_text") or "").lower()


def test_install_cmd_download(client, admin_session):
    """Un lien d'installation expose un installeur .cmd double-cliquable (auto-élévation)."""
    r = admin_session.post("/api/v1/install-tokens", json={"label": "test-cmd"})
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    token = body["token"]
    assert body.get("installer_cmd_url", "").endswith("/install/" + token + "/installer.cmd")

    # Téléchargement (sans session, gardé par le jeton).
    dl = client.get(f"/api/v1/install/{token}/installer.cmd")
    assert dl.status_code == 200
    cd = dl.headers.get("Content-Disposition", "")
    assert "attachment" in cd and "TrueSight-Installer.cmd" in cd
    text = dl.get_data(as_text=True)
    assert ("/install.ps1?t=" + token) in text  # bootstrap avec le jeton
    assert "RunAs" in text                       # auto-élévation UAC

    # Jeton inexistant → 403.
    assert client.get("/api/v1/install/inexistant/installer.cmd").status_code == 403


# --------------------------------------------------------------------------
# Lien d'installation : ré-afficher la commande d'un lien actif
# --------------------------------------------------------------------------
def test_install_token_show_command(client, admin_session):
    """La commande d'un lien actif est ré-affichable (one-liner + .cmd) et auditée."""
    created = admin_session.post("/api/v1/install-tokens", json={"label": "revoir"}).get_json()
    tid, token = created["id"], created["token"]

    # La liste signale que la commande est ré-affichable.
    rows = admin_session.get("/api/v1/install-tokens").get_json()
    row = [r for r in rows if r["id"] == tid][0]
    assert row["can_show_command"] is True

    # Ré-affichage : le one-liner contient le jeton en clair.
    cmd = admin_session.get(f"/api/v1/install-tokens/{tid}/command")
    assert cmd.status_code == 200, cmd.get_data(as_text=True)
    body = cmd.get_json()
    assert token in body["one_liner"]
    assert body["installer_cmd_url"].endswith(f"/install/{token}/installer.cmd")

    # Audit de la lecture sensible.
    audit = admin_session.get("/api/v1/audit?limit=50").get_json()
    assert "install.token.view" in [e["action"] for e in audit]


def test_install_token_command_gone_after_revoke(client, admin_session):
    """Après révocation : la commande n'est plus disponible (409) et le jeton clair est purgé."""
    created = admin_session.post("/api/v1/install-tokens", json={"label": "r2"}).get_json()
    tid = created["id"]
    assert admin_session.delete(f"/api/v1/install-tokens/{tid}").status_code == 200

    assert admin_session.get(f"/api/v1/install-tokens/{tid}/command").status_code == 409
    rows = admin_session.get("/api/v1/install-tokens").get_json()
    row = [r for r in rows if r["id"] == tid][0]
    assert row["can_show_command"] is False


def test_install_token_command_requires_login(client):
    """Sans session, la commande n'est pas révélée."""
    assert client.get("/api/v1/install-tokens/00000000-0000-0000-0000-000000000000/command",
                      headers={"Accept": "application/json"}).status_code == 401


# --------------------------------------------------------------------------
# Transfert de fichiers (bureau à distance) — audit serveur + UI
# --------------------------------------------------------------------------
def test_remote_file_audit(client, admin_session):
    """Le transfert de fichier est journalisé (audit) avec sa direction et son nom."""
    agent_id, _ = _enroll(client, "MACHINE-FILES")
    r = admin_session.post(
        f"/api/v1/agents/{agent_id}/remote-file-audit",
        json={"direction": "down", "name": "rapport.pdf", "size": 1234, "path": "C:\\\\Users\\\\x\\\\rapport.pdf"},
    )
    assert r.status_code == 200, r.get_data(as_text=True)
    audit = admin_session.get("/api/v1/audit?limit=50").get_json()
    entry = [e for e in audit if e["action"] == "remote.file"]
    assert entry, "audit remote.file manquant"
    assert entry[0]["details"]["direction"] == "down"
    assert entry[0]["details"]["name"] == "rapport.pdf"


def test_remote_file_audit_requires_admin(client):
    """Sans session admin, l'audit de transfert est refusé."""
    assert client.post("/api/v1/agents/00000000-0000-0000-0000-000000000000/remote-file-audit",
                       json={"direction": "up"}).status_code == 401


def test_agent_detail_has_files_panel(client, admin_session):
    """La fiche poste (admin) embarque le bouton et le panneau Fichiers du bureau à distance."""
    agent_id, _ = _enroll(client, "MACHINE-FILESUI")
    html = admin_session.get(f"/agents/{agent_id}").get_data(as_text=True)
    for marker in ("remote-files", "remote-files-panel", "rf-list", "rf-upload"):
        assert marker in html, f"marqueur panneau Fichiers manquant : {marker}"


# --------------------------------------------------------------------------
# Supervision des services Windows + auto-remédiation
# --------------------------------------------------------------------------
def _hb_services(client, agent_id, token, services):
    return client.post(
        f"/api/v1/agents/{agent_id}/heartbeat",
        json={"metrics": {}, "services": services}, headers=_auth(token),
    )


def test_heartbeat_services_upsert(client, admin_session):
    """Le heartbeat avec 'services' upsert AgentServices ; GET /services le renvoie."""
    agent_id, token = _enroll(client, "MACHINE-SVC1")
    r = _hb_services(client, agent_id, token,
                     [{"name": "Spooler", "state": "running", "start_mode": "auto"}])
    assert r.status_code == 200
    data = admin_session.get(f"/api/v1/agents/{agent_id}/services").get_json()
    assert any(s["name"] == "Spooler" for s in data["services"])


def test_service_down_rule_seeded(client, admin_session, app):
    """La règle service_down est créée au boot."""
    from app.extensions import db
    from app.models import AlertRule
    with app.app_context():
        assert db.session.query(AlertRule).filter_by(type="service_down").first() is not None


def test_service_watch_crud(client, admin_session):
    """CRUD d'un service surveillé (admin)."""
    r = admin_session.post("/api/v1/service-watches",
                           json={"service_name": "Spooler", "auto_restart": False})
    assert r.status_code == 201, r.get_data(as_text=True)
    wid = r.get_json()["id"]
    assert any(w["service_name"] == "Spooler" for w in admin_session.get("/api/v1/service-watches").get_json())
    p = admin_session.patch(f"/api/v1/service-watches/{wid}", json={"auto_restart": True})
    assert p.get_json()["auto_restart"] is True
    assert admin_session.delete(f"/api/v1/service-watches/{wid}").status_code == 200


def test_service_watch_requires_admin(client):
    assert client.post("/api/v1/service-watches", json={"service_name": "X"}).status_code == 401


def test_service_down_alert_and_resolution(client, admin_session, app):
    """Service surveillé arrêté → alerte service_down (avec contexte) ; revenu → résolue."""
    from app import alerts
    agent_id, token = _enroll(client, "MACHINE-SVC2")
    admin_session.post("/api/v1/service-watches", json={"service_name": "MyApp", "auto_restart": False})

    _hb_services(client, agent_id, token, [{"name": "MyApp", "state": "stopped", "start_mode": "auto"}])
    with app.app_context():
        alerts.evaluate_all(app)
    sd = [a for a in admin_session.get("/api/v1/alerts").get_json()
          if a["type"] == "service_down" and a["agent_id"] == agent_id]
    assert sd and sd[0]["context"] and "MyApp" in sd[0]["context"]["services"]

    _hb_services(client, agent_id, token, [{"name": "MyApp", "state": "running", "start_mode": "auto"}])
    with app.app_context():
        alerts.evaluate_all(app)
    active = [a for a in admin_session.get("/api/v1/alerts?status=active").get_json()
              if a["type"] == "service_down" and a["agent_id"] == agent_id]
    assert not active


def test_service_down_no_false_positive_without_report(client, admin_session, app):
    """Un poste sans AgentServices ne déclenche pas service_down."""
    from app import alerts
    agent_id, _ = _enroll(client, "MACHINE-SVC2B")
    admin_session.post("/api/v1/service-watches", json={"service_name": "MyApp", "auto_restart": False})
    with app.app_context():
        alerts.evaluate_all(app)
    sd = [a for a in admin_session.get("/api/v1/alerts").get_json()
          if a["type"] == "service_down" and a["agent_id"] == agent_id]
    assert not sd


def test_service_down_auto_remediation(client, admin_session, app):
    """auto_restart=True + service arrêté → Command système Restart-Service + audit."""
    import uuid as _uuid
    from app import alerts
    from app.extensions import db
    from app.models import Command, RemediationAttempt
    agent_id, token = _enroll(client, "MACHINE-SVC3")
    admin_session.post("/api/v1/service-watches", json={"service_name": "MyApp", "auto_restart": True})
    _hb_services(client, agent_id, token, [{"name": "MyApp", "state": "stopped", "start_mode": "auto"}])
    with app.app_context():
        alerts.evaluate_all(app)
        cmds = db.session.query(Command).filter_by(agent_id=_uuid.UUID(agent_id)).all()
        rem = [c for c in cmds if "Restart-Service" in (c.command_text or "")]
        assert rem, "aucune commande de remédiation créée"
        assert rem[0].created_by is None  # commande système
        assert db.session.query(RemediationAttempt).filter_by(agent_id=_uuid.UUID(agent_id)).count() == 1
    assert "remediation.auto" in [e["action"] for e in admin_session.get("/api/v1/audit?limit=50").get_json()]


def test_no_remediation_when_opt_out(client, admin_session, app):
    """auto_restart=False → alerte mais AUCUNE commande de remédiation."""
    import uuid as _uuid
    from app import alerts
    from app.extensions import db
    from app.models import Command
    agent_id, token = _enroll(client, "MACHINE-SVC3B")
    admin_session.post("/api/v1/service-watches", json={"service_name": "MyApp", "auto_restart": False})
    _hb_services(client, agent_id, token, [{"name": "MyApp", "state": "stopped", "start_mode": "auto"}])
    with app.app_context():
        alerts.evaluate_all(app)
        assert db.session.query(Command).filter_by(agent_id=_uuid.UUID(agent_id)).count() == 0


def test_remediation_anti_double(client, admin_session, app):
    """Deux cycles d'affilée ne créent qu'UNE commande (anti-doublon/cooldown)."""
    import uuid as _uuid
    from app import alerts
    from app.extensions import db
    from app.models import Command
    agent_id, token = _enroll(client, "MACHINE-SVC4")
    admin_session.post("/api/v1/service-watches", json={"service_name": "MyApp", "auto_restart": True})
    _hb_services(client, agent_id, token, [{"name": "MyApp", "state": "stopped", "start_mode": "auto"}])
    with app.app_context():
        alerts.evaluate_all(app)
        alerts.evaluate_all(app)
        assert db.session.query(Command).filter_by(agent_id=_uuid.UUID(agent_id)).count() == 1


def test_remediation_rejects_injection_name(client, admin_session, app):
    """Un nom de service avec caractères dangereux ne produit aucune commande."""
    import uuid as _uuid
    from app import alerts
    from app.extensions import db
    from app.models import Command
    agent_id, token = _enroll(client, "MACHINE-SVC5")
    admin_session.post("/api/v1/service-watches", json={"service_name": "Bad; Stop-Computer", "auto_restart": True})
    _hb_services(client, agent_id, token, [{"name": "Bad; Stop-Computer", "state": "stopped", "start_mode": "auto"}])
    with app.app_context():
        alerts.evaluate_all(app)
        assert db.session.query(Command).filter_by(agent_id=_uuid.UUID(agent_id)).count() == 0


# --------------------------------------------------------------------------
# Long-polling des commandes (réveil immédiat de l'agent)
# --------------------------------------------------------------------------
def test_longpoll_absent_wait_is_immediate(client, admin_session):
    """Sans ?wait=, la réponse est immédiate : comportement historique intact
    (les agents antérieurs ne doivent subir aucun changement)."""
    import time as _t
    agent_id, token = _enroll(client, "MACHINE-LP1")
    t0 = _t.monotonic()
    r = client.get(f"/api/v1/agents/{agent_id}/commands", headers=_auth(token))
    assert r.status_code == 200
    assert r.get_json()["commands"] == []
    assert _t.monotonic() - t0 < 0.5


def test_longpoll_waits_then_returns_empty(client, admin_session):
    """Avec ?wait=, sans travail, la requête est tenue puis rendue à vide."""
    import time as _t
    agent_id, token = _enroll(client, "MACHINE-LP2")
    t0 = _t.monotonic()
    r = client.get(f"/api/v1/agents/{agent_id}/commands?wait=1", headers=_auth(token))
    elapsed = _t.monotonic() - t0
    assert r.status_code == 200
    assert r.get_json()["commands"] == []
    assert elapsed >= 0.9, f"le serveur n'a pas attendu (={elapsed:.2f}s)"


def test_longpoll_kill_switch_returns_immediately(client, admin_session, app):
    """COMMANDS_LONGPOLL_MAX_SECONDS=0 → coupe-circuit : réponse immédiate même
    avec ?wait= (retour au sondage sans redéployer les agents)."""
    import time as _t
    agent_id, token = _enroll(client, "MACHINE-LP3")
    old = app.config["COMMANDS_LONGPOLL_MAX_SECONDS"]
    app.config["COMMANDS_LONGPOLL_MAX_SECONDS"] = 0
    try:
        t0 = _t.monotonic()
        r = client.get(f"/api/v1/agents/{agent_id}/commands?wait=5", headers=_auth(token))
        assert r.status_code == 200
        assert _t.monotonic() - t0 < 0.5
    finally:
        app.config["COMMANDS_LONGPOLL_MAX_SECONDS"] = old


def test_wake_hook_fires_on_command_and_remote_session(client, admin_session, app):
    """Le hook after_commit réveille l'agent pour TOUT chemin de création :
    c'est ce qui rend la prise en main quasi instantanée."""
    from app import wake
    agent_id, _token = _enroll(client, "MACHINE-LP4")

    # Une commande créée par l'admin doit positionner l'événement de l'agent.
    ev = wake.arm(agent_id)
    assert not ev.is_set()
    r = admin_session.post(
        f"/api/v1/agents/{agent_id}/commands",
        json={"shell": "cmd", "command_text": "echo hello"},
    )
    assert r.status_code == 201, r.get_data(as_text=True)
    assert ev.is_set(), "commande créée mais agent non réveillé"

    # Idem pour une demande de bureau à distance (même hook, modèle différent).
    ev2 = wake.arm(agent_id)
    assert not ev2.is_set()
    rs = admin_session.post(f"/api/v1/agents/{agent_id}/remote-session", json={})
    assert rs.status_code == 201, rs.get_data(as_text=True)
    assert ev2.is_set(), "session distante créée mais agent non réveillé"


def test_longpoll_returns_pending_work_without_waiting(client, admin_session):
    """Si du travail existe DÉJÀ, ?wait= ne retarde pas la réponse."""
    import time as _t
    agent_id, token = _enroll(client, "MACHINE-LP5")
    admin_session.post(
        f"/api/v1/agents/{agent_id}/commands",
        json={"shell": "cmd", "command_text": "echo x"},
    )
    t0 = _t.monotonic()
    r = client.get(f"/api/v1/agents/{agent_id}/commands?wait=5", headers=_auth(token))
    assert r.status_code == 200
    assert len(r.get_json()["commands"]) == 1
    assert _t.monotonic() - t0 < 0.5


def test_remote_viewer_has_reconnect_and_diagnostics(client, admin_session):
    """Le viewer expose l'indicateur de phase, la reconnexion auto et le
    diagnostic « pas d'image » (garde anti-régression de l'écran noir muet)."""
    agent_id, _ = _enroll(client, "MACHINE-RMT")
    html = admin_session.get(f"/agents/{agent_id}").get_data(as_text=True)
    assert "remote-phase" in html, "indicateur de phase absent du gabarit"
    js = admin_session.get("/static/js/remote.js").get_data(as_text=True)
    for marker in ("scheduleReconnect", "diagnoseNoFrame", "noteFrameReceived",
                   "MAX_RECONNECT", "teardownTransport"):
        assert marker in js, f"marqueur de robustesse manquant : {marker}"
    # Le clic manuel doit passer par un wrapper (sinon l'événement = isRetry truthy).
    assert "startSession(false)" in js


def test_remote_viewer_has_clipboard(client, admin_session):
    """Le presse-papiers partagé (texte) est exposé : bouton, panneau, protocole."""
    agent_id, _ = _enroll(client, "MACHINE-CLIP")
    html = admin_session.get(f"/agents/{agent_id}").get_data(as_text=True)
    for marker in ("remote-clip", "remote-clip-panel", "rc-text", "rc-pull", "rc-push"):
        assert marker in html, f"marqueur presse-papiers manquant : {marker}"
    js = admin_session.get("/static/js/remote.js").get_data(as_text=True)
    for marker in ('"clip_get"', '"clip_set"', "CLIP_ERR", "copyToLocalClipboard"):
        assert marker in js, f"marqueur presse-papiers manquant dans le viewer : {marker}"


def test_services_tab_in_catalog(client, admin_session):
    """L'onglet 'services' est dans le catalogue canonique (UI Réglages)."""
    tabs = admin_session.get("/api/v1/settings/preferences").get_json()["tabs"]
    assert any(t["key"] == "services" for t in tabs)


def test_agent_detail_has_services_panel(client, admin_session):
    """La fiche poste embarque l'onglet et le panneau Services."""
    agent_id, _ = _enroll(client, "MACHINE-SVCUI")
    html = admin_session.get(f"/agents/{agent_id}").get_data(as_text=True)
    for marker in ("panel-services", "svc-body", "svc-load", 'data-tab="services"'):
        assert marker in html, f"marqueur panneau Services manquant : {marker}"


def test_settings_has_service_watches_panel(client, admin_session):
    """La page Réglages embarque le formulaire 'Services supervisés'."""
    html = admin_session.get("/settings").get_data(as_text=True)
    for marker in ("sw-form", "sw-body", "Services supervisés"):
        assert marker in html, f"marqueur panneau supervision manquant : {marker}"


# --------------------------------------------------------------------------
# Préférences UI — ordre des onglets de la fiche poste
# --------------------------------------------------------------------------
def test_settings_preferences_default(client, admin_session):
    """GET /settings/preferences renvoie le catalogue d'onglets + un ordre vide par défaut."""
    resp = admin_session.get("/api/v1/settings/preferences")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["tab_order"] == []
    keys = [t["key"] for t in data["tabs"]]
    for k in ("remote", "terminal", "hardware", "patches"):
        assert k in keys


def test_settings_tab_order_requires_login(client):
    """Sans session, l'enregistrement de l'ordre est refusé."""
    assert client.post("/api/v1/settings/tab-order", json={"order": ["remote"]}).status_code == 401


def test_settings_tab_order_save_filters_and_persists(client, admin_session):
    """POST filtre les clés inconnues + doublons, et l'ordre persiste (GET le renvoie)."""
    resp = admin_session.post(
        "/api/v1/settings/tab-order",
        json={"order": ["hardware", "bogus", "remote", "hardware", "terminal"]},
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()["tab_order"] == ["hardware", "remote", "terminal"]

    # Persistance.
    again = admin_session.get("/api/v1/settings/preferences").get_json()
    assert again["tab_order"] == ["hardware", "remote", "terminal"]

    # Réinitialisation (liste vide).
    reset = admin_session.post("/api/v1/settings/tab-order", json={"order": []})
    assert reset.get_json()["tab_order"] == []


def test_settings_tab_order_invalid_type(client, admin_session):
    """Un champ order non-liste est rejeté (400)."""
    assert admin_session.post(
        "/api/v1/settings/tab-order", json={"order": "remote"}
    ).status_code == 400


def test_agent_detail_embeds_tab_order(client, admin_session):
    """L'ordre enregistré est injecté dans la fiche poste (data-tab-order)."""
    agent_id, _ = _enroll(client, "MACHINE-TABORDER")
    admin_session.post("/api/v1/settings/tab-order", json={"order": ["hardware", "remote"]})
    html = admin_session.get(f"/agents/{agent_id}").get_data(as_text=True)
    assert "data-tab-order=" in html
    assert "hardware" in html

# --------------------------------------------------------------------------
# Veille externe ("homme mort") — signal de vie sortant
# --------------------------------------------------------------------------
def test_watchdog_ping_disabled_by_default(app, monkeypatch):
    """Sans URL configurée, aucun appel réseau n'est tenté."""
    import requests
    from app import tasks

    called = []
    monkeypatch.setattr(requests, "get", lambda *a, **k: called.append(a))
    app.config["WATCHDOG_PING_URL"] = ""
    tasks._ping_watchdog(app)
    assert called == []


def test_watchdog_ping_calls_url(app, monkeypatch):
    """Avec une URL, le signal de vie est émis (avec un délai borné)."""
    import requests
    from app import tasks

    seen = {}

    def fake_get(url, **kwargs):
        seen["url"] = url
        seen["timeout"] = kwargs.get("timeout")
        return None

    monkeypatch.setattr(requests, "get", fake_get)
    app.config["WATCHDOG_PING_URL"] = "https://hc-ping.example/abc"
    tasks._ping_watchdog(app)
    assert seen["url"] == "https://hc-ping.example/abc"
    assert seen["timeout"] and seen["timeout"] <= 10


def test_watchdog_ping_never_raises(app, monkeypatch):
    """Une veille injoignable ne doit JAMAIS perturber la boucle de fond."""
    import requests
    from app import tasks

    def boom(*a, **k):
        raise requests.exceptions.ConnectionError("injoignable")

    monkeypatch.setattr(requests, "get", boom)
    app.config["WATCHDOG_PING_URL"] = "https://hc-ping.example/abc"
    tasks._ping_watchdog(app)  # ne doit pas lever

# --------------------------------------------------------------------------
# Wake-on-LAN : réveil via un poste relais du même emplacement
# --------------------------------------------------------------------------
def _wol_setup(client, admin_session, app, *, with_mac=True, with_site=True,
               peer_online=True):
    """Prépare une cible (éteinte) et un poste relais du même emplacement."""
    import uuid as _uuid
    from datetime import timedelta
    from app.extensions import db
    from app.models import Agent, utcnow

    target_id, ttok = _enroll(client, "MACHINE-CIBLE")
    peer_id, ptok = _enroll(client, "MACHINE-RELAIS")

    if with_mac:
        client.post(f"/api/v1/agents/{target_id}/inventory",
                    json={"hardware": {"mac_addresses": ["aa-bb-cc-dd-ee-01"]}, "software": []},
                    headers=_auth(ttok))

    if with_site:
        site_id = admin_session.post("/api/v1/sites", json={"name": "Agence Nord"}).get_json()["id"]
        for a in (target_id, peer_id):
            admin_session.post(f"/api/v1/agents/{a}/site", json={"site_id": site_id})

    if peer_online:
        client.post(f"/api/v1/agents/{peer_id}/heartbeat", json={"metrics": {}}, headers=_auth(ptok))

    # La CIBLE doit être vue comme hors ligne : on vieillit son dernier contact.
    with app.app_context():
        t = db.session.get(Agent, _uuid.UUID(target_id))
        t.last_seen_at = utcnow() - timedelta(hours=4)
        if not peer_online:
            p = db.session.get(Agent, _uuid.UUID(peer_id))
            p.last_seen_at = utcnow() - timedelta(hours=4)
        db.session.commit()

    return target_id, peer_id


def test_wake_queues_command_on_relay(client, admin_session, app):
    """Le réveil crée une commande sur le RELAIS (la cible est éteinte)."""
    import uuid as _uuid
    from app.extensions import db
    from app.models import Command

    target_id, peer_id = _wol_setup(client, admin_session, app)
    r = admin_session.post(f"/api/v1/agents/{target_id}/wake", json={})
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    assert body["macs"] == ["AA:BB:CC:DD:EE:01"]   # normalisée
    # Le libellé du relais est informatif ; ce qui compte est vérifié
    # ci-dessous : la commande part bien sur le poste RELAIS.
    assert isinstance(body["relay"], str) and body["relay"]

    with app.app_context():
        cmd = db.session.get(Command, _uuid.UUID(body["command_id"]))
        # La commande part sur le relais, PAS sur la cible.
        assert str(cmd.agent_id) == peer_id
        assert cmd.shell == "powershell"
        assert "AA:BB:CC:DD:EE:01" in cmd.command_text
        assert "New-Object byte[] 102" in cmd.command_text


def test_wake_refuses_without_mac(client, admin_session, app):
    """Sans adresse MAC connue, refus explicite (409) plutôt qu'un envoi inutile."""
    target_id, _ = _wol_setup(client, admin_session, app, with_mac=False)
    r = admin_session.post(f"/api/v1/agents/{target_id}/wake", json={})
    assert r.status_code == 409
    assert "MAC" in r.get_json()["error"]


def test_wake_refuses_without_site(client, admin_session, app):
    """Sans emplacement, on ne sait pas qui partage le réseau local : refus."""
    target_id, _ = _wol_setup(client, admin_session, app, with_site=False)
    r = admin_session.post(f"/api/v1/agents/{target_id}/wake", json={})
    assert r.status_code == 409
    assert "emplacement" in r.get_json()["error"]


def test_wake_refuses_without_online_relay(client, admin_session, app):
    """Aucun poste allumé sur le site : rien ne peut émettre le paquet."""
    target_id, _ = _wol_setup(client, admin_session, app, peer_online=False)
    r = admin_session.post(f"/api/v1/agents/{target_id}/wake", json={})
    assert r.status_code == 409
    assert "en ligne" in r.get_json()["error"]


def test_wake_requires_admin(client, app):
    """Le réveil est une action d'administration."""
    agent_id, _ = _enroll(client, "MACHINE-WOL-ANON")
    assert client.post(f"/api/v1/agents/{agent_id}/wake", json={}).status_code == 401

def test_wake_button_present_in_ui(client, admin_session):
    """Le bouton Réveiller est exposé et câblé sur le bon endpoint."""
    agent_id, _ = _enroll(client, "MACHINE-WOL-UI")
    html = admin_session.get(f"/agents/{agent_id}").get_data(as_text=True)
    assert 'id="qa-wake"' in html
    js = admin_session.get("/static/js/agent_detail.js").get_data(as_text=True)
    assert '"/wake"' in js or "/wake" in js
    # Le bouton n'a pas de data-action : la boucle generique doit l'ignorer,
    # sinon un clic partirait sur /quick-action avec une action indefinie.
    assert "if (!action) return;" in js

# --------------------------------------------------------------------------
# Colonne « Session » du parc : dernière session utilisateur + filtre
# --------------------------------------------------------------------------
def test_agents_list_exposes_logged_in_user(client, admin_session):
    """La liste du parc expose la dernière session connue (sans requête en plus :
    elle vient de la dernière métrique, déjà chargée)."""
    agent_id, token = _enroll(client, "MACHINE-SESS")
    client.post(f"/api/v1/agents/{agent_id}/heartbeat",
                json={"metrics": {"cpu_pct": 5, "logged_in_user": r"MEDICOFI\jdupont"}},
                headers=_auth(token))
    rows = admin_session.get("/api/v1/agents").get_json()
    row = next(r for r in rows if r["id"] == agent_id)
    assert row["logged_in_user"] == r"MEDICOFI\jdupont"


def test_agents_list_filters_by_session(client, admin_session):
    """?user= filtre en sous-chaîne insensible à la casse ; 'none' ne garde que
    les postes sans session ouverte."""
    a_id, a_tok = _enroll(client, "MACHINE-SESS-A")
    b_id, b_tok = _enroll(client, "MACHINE-SESS-B")
    client.post(f"/api/v1/agents/{a_id}/heartbeat",
                json={"metrics": {"logged_in_user": r"MEDICOFI\alice"}}, headers=_auth(a_tok))
    client.post(f"/api/v1/agents/{b_id}/heartbeat",
                json={"metrics": {"logged_in_user": ""}}, headers=_auth(b_tok))

    # Recherche par prénom, casse indifférente.
    ids = [r["id"] for r in admin_session.get("/api/v1/agents?user=ALICE").get_json()]
    assert a_id in ids and b_id not in ids

    # 'none' = postes sans session.
    ids = [r["id"] for r in admin_session.get("/api/v1/agents?user=none").get_json()]
    assert b_id in ids and a_id not in ids

    # Sans filtre, les deux sont présents.
    ids = [r["id"] for r in admin_session.get("/api/v1/agents").get_json()]
    assert a_id in ids and b_id in ids


def test_csv_export_has_session_column_and_filter(client, admin_session):
    """L'export CSV porte la colonne Session et respecte le même filtre, sinon le
    fichier ne correspondrait pas à ce qui est affiché."""
    agent_id, token = _enroll(client, "MACHINE-SESS-CSV")
    client.post(f"/api/v1/agents/{agent_id}/heartbeat",
                json={"metrics": {"logged_in_user": r"MEDICOFI\bob"}}, headers=_auth(token))
    csv_all = admin_session.get("/api/v1/agents/export.csv").get_data(as_text=True)
    assert "Session" in csv_all.splitlines()[0]
    assert "bob" in csv_all
    # Filtre appliqué à l'export.
    csv_other = admin_session.get("/api/v1/agents/export.csv?user=zzz-inexistant").get_data(as_text=True)
    assert "bob" not in csv_other


def test_agents_page_has_session_column(client, admin_session):
    """La page du parc affiche la colonne et la recherche la prend en compte."""
    html = admin_session.get("/agents").get_data(as_text=True)
    assert "<th>Session</th>" in html
    js = admin_session.get("/static/js/agents.js").get_data(as_text=True)
    assert "r.logged_in_user" in js
    assert "sessionCell" in js

