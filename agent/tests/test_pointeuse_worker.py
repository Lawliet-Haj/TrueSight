"""Fil des pointeuses, compte rendu au serveur, IP locales, arrêt du programme de lecture
pendant une mise à jour, et branchement dans la boucle du battement."""
import socket
import threading
import time
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import psutil

from truesight_agent import __version__, collectors, updater
from truesight_agent import config as cfg
from truesight_agent import runner as runner_mod
from truesight_agent.client import ApiClient, ApiResult, AuthError
from truesight_agent.pointeuse.worker import PointeuseWorker

AGENT = Path(__file__).resolve().parent.parent
T_OK = datetime(2026, 12, 2, 9, 3, 0, tzinfo=timezone.utc)
T_TROP_TARD = datetime(2026, 12, 2, 9, 3, 31, tzinfo=timezone.utc)


def tache(job_id, deadline="2026-12-02T09:04:00Z"):
    return {"job_id": job_id, "kind": "sync", "name": "Tana", "deadline": deadline}


class FauxClient:
    def __init__(self, erreurs=()):
        self.rapports, self.erreurs = [], list(erreurs)

    def report_pointeuse_job(self, job_id, report):
        self.rapports.append((job_id, report))
        if self.erreurs:
            erreur = self.erreurs.pop(0)
            if erreur:
                raise erreur
        return ApiResult(True, 200, {"ok": True})


class FauxExecuter:
    def __init__(self, erreur_pour=()):
        self.vus, self.erreur_pour = [], set(erreur_pour)

    def __call__(self, job):
        self.vus.append(job["job_id"])
        if job["job_id"] in self.erreur_pour:
            raise RuntimeError("boum")
        return {"ok": True, "error_kind": None, "message": None, "sent": 3}


def faire_tourner(worker, client, attendus):
    stop = threading.Event()
    fil = threading.Thread(target=worker.run, args=(stop,), daemon=True)
    fil.start()
    limite = time.monotonic() + 5
    while len(client.rapports) < attendus and time.monotonic() < limite:
        time.sleep(0.01)
    time.sleep(0.1)   # laisse passer un éventuel compte rendu de trop
    stop.set()
    fil.join(5)
    assert not fil.is_alive()


def test_worker_skips_duplicate_job_ids():
    client, executer = FauxClient(), FauxExecuter()
    worker = PointeuseWorker(client, executer=executer, now=lambda: T_OK)
    worker.submit([tache("j-1"), tache("j-1")])
    worker.submit([tache("j-1"), tache("j-2")])
    worker.submit([])
    faire_tourner(worker, client, 2)
    assert executer.vus == ["j-1", "j-2"]
    assert [job_id for job_id, _ in client.rapports] == ["j-1", "j-2"]
    assert client.rapports[0][1]["sent"] == 3


def test_worker_expired_job_reported_without_reading():
    client, executer = FauxClient(), FauxExecuter()
    worker = PointeuseWorker(client, executer=executer, now=lambda: T_TROP_TARD)
    worker.submit([tache("j-1")])
    faire_tourner(worker, client, 1)
    assert executer.vus == []
    (job_id, rapport), = client.rapports
    assert job_id == "j-1"
    assert rapport["ok"] is False and rapport["error_kind"] == "pointeuse_erreur"
    assert "délai" in rapport["message"].lower()
    assert rapport["sent"] is None


def test_worker_never_lets_an_error_escape():
    client = FauxClient(erreurs=[AuthError("HTTP 401"), RuntimeError("réseau")])
    executer = FauxExecuter(erreur_pour={"j-1"})
    worker = PointeuseWorker(client, executer=executer, now=lambda: T_OK)
    worker.submit([tache("j-1"), tache("j-2"), tache("j-3"), tache("j-4", deadline="pas une date")])
    worker.submit(None)
    worker.submit(["pas un dict", {"kind": "sync"}])
    faire_tourner(worker, client, 4)
    assert executer.vus == ["j-1", "j-2", "j-3"]
    rapports = dict(client.rapports)
    assert list(rapports) == ["j-1", "j-2", "j-3", "j-4"]
    assert rapports["j-1"]["ok"] is False and rapports["j-1"]["error_kind"] == "pointeuse_erreur"
    assert "boum" not in rapports["j-1"]["message"]
    assert rapports["j-3"]["ok"] is True
    assert rapports["j-4"]["ok"] is False and rapports["j-4"]["error_kind"] == "pointeuse_erreur"


class FausseSession:
    def __init__(self):
        self.headers, self.appels = {}, []

    def request(self, method, url, **kw):
        self.appels.append((method, url, kw))
        return SimpleNamespace(status_code=200, headers={}, json=lambda: {"ok": True})


def test_report_pointeuse_job_posts_to_agent_route():
    client = ApiClient("https://ts.exemple.fr/")
    client._session = FausseSession()
    assert client.report_pointeuse_job("j-1", {"ok": True}).ok is False   # pas encore enrôlé
    client.set_credentials("a-1", "jeton-agent")
    res = client.report_pointeuse_job("j-1", {"ok": True, "sent": 3})
    assert res.ok is True and res.data == {"ok": True}
    (methode, url, kw), = client._session.appels
    assert methode == "POST"
    assert url == "https://ts.exemple.fr/api/v1/agents/a-1/pointeuse-jobs/j-1"
    assert kw["json"] == {"ok": True, "sent": 3}


Adr = namedtuple("Adr", "family address netmask broadcast ptp")


def test_collect_local_ipv4_format(monkeypatch):
    lien = getattr(psutil, "AF_LINK", -1)
    cartes = {
        "Ethernet": [Adr(lien, "5C-60-BA-C8-BF-2C", None, None, None),
                     Adr(socket.AF_INET, "10.216.1.129", "255.255.255.0", None, None),
                     Adr(socket.AF_INET6, "fe80::1", None, None, None)],
        "Wi-Fi": [Adr(socket.AF_INET, "169.254.96.108", "255.255.0.0", None, None)],
        "Loopback": [Adr(socket.AF_INET, "127.0.0.1", "255.0.0.0", None, None)],
        "Double": [Adr(socket.AF_INET, "10.216.1.129", "255.255.255.0", None, None)],
        "Sans masque": [Adr(socket.AF_INET, "192.168.1.5", None, None, None)],
    }
    monkeypatch.setattr(collectors.psutil, "net_if_addrs", lambda: cartes)
    assert collectors.collect_local_ipv4() == ["10.216.1.129/24"]

    cartes["VPN"] = [Adr(socket.AF_INET, "10.8.0.2", "255.255.255.252", None, None),
                     Adr(socket.AF_INET, "9.9.9.9", "255.255.0.0", None, None)]
    assert collectors.collect_local_ipv4() == ["9.9.9.9/16", "10.8.0.2/30", "10.216.1.129/24"]


def test_collect_local_ipv4_never_raises(monkeypatch):
    def panne():
        raise OSError("plus de carte")
    monkeypatch.setattr(collectors.psutil, "net_if_addrs", panne)
    assert collectors.collect_local_ipv4() == []


def test_update_script_stops_pointeuse_helper():
    script = updater._APPLY_SCRIPT
    arret = 'taskkill.exe /F /T /IM "truesight-pointeuse.exe"'
    assert arret in script
    assert script.index(arret) < script.index("Copy-Item")
    assert 'Get-Process -Name "truesight-agent","truesight-pointeuse"' in script   # attente
    assert script.isascii()


def test_installer_stops_pointeuse_helper():
    brut = (AGENT / "installer" / "preuninstall.ps1").read_bytes()
    assert brut.isascii()                    # lancé par « powershell -File » (PS 5.1)
    assert b'Get-Process -Name "truesight-pointeuse"' in brut
    iss = (AGENT / "installer" / "truesight.iss").read_text(encoding="utf-8-sig")
    debut = iss.index("procedure StopExistingAgent")
    arret = iss[debut:iss.index("end;", debut)]
    assert "Get-Process truesight-pointeuse -ErrorAction SilentlyContinue | Stop-Process" in arret
    assert "Get-Process truesight-agent,truesight-pointeuse" in arret
    lignes = [l for l in arret.splitlines() if l.strip().startswith(("ps :=", "+ '"))]
    assert lignes and all(l.isascii() for l in lignes)


def test_version_accepted_by_server_for_pointeuses():
    assert updater._parse(__version__) >= (1, 6, 0)


JOB = {"job_id": "j-1", "kind": "sync", "deadline": "2026-12-02T09:04:00Z"}


def _runner(monkeypatch, reponses, soumettre):
    conf = cfg.AgentConfig("https://ts.exemple.fr", "", True, 30, 10, 24)
    r = runner_mod.AgentRunner(conf)
    monkeypatch.setattr(runner_mod.collectors, "collect_metrics", lambda: {"cpu_pct": 1.0})
    monkeypatch.setattr(runner_mod.collectors, "collect_services", lambda: [])
    ips = iter([["10.216.1.129/24"], ["10.216.1.130/24"]])
    monkeypatch.setattr(runner_mod.collectors, "collect_local_ipv4", lambda: next(ips))
    monkeypatch.setattr("truesight_agent.terminal.session.conpty_usable_here", lambda: False)
    monkeypatch.setattr(r, "_sleep", lambda s: r._stop_event.is_set())
    metas = []

    class Client:
        def heartbeat(self, metrics, meta=None, services=None):
            metas.append(dict(meta))
            if len(metas) >= len(reponses):
                r._stop_event.set()
            return reponses[len(metas) - 1]

    r.client = Client()
    r._pointeuse_worker = SimpleNamespace(submit=soumettre)
    return r, metas


def test_heartbeat_sends_local_ipv4_and_submits_jobs(monkeypatch):
    soumis = []
    reponses = [ApiResult(True, 200, {"ok": True, "pointeuse_jobs": [JOB]}),
                ApiResult(True, 200, {"ok": True})]
    r, metas = _runner(monkeypatch, reponses, soumis.append)
    r._heartbeat_loop()
    assert [m["local_ipv4"] for m in metas] == [["10.216.1.129/24"], ["10.216.1.130/24"]]
    assert metas[0]["agent_version"] == __version__
    assert soumis == [[JOB], []]


def test_heartbeat_survives_pointeuse_worker_failure(monkeypatch):
    def casse(jobs):
        raise RuntimeError("fil des pointeuses en panne")
    reponses = [ApiResult(True, 200, {"ok": True, "pointeuse_jobs": [JOB]}),
                ApiResult(True, 200, {"ok": True})]
    r, metas = _runner(monkeypatch, reponses, casse)
    r._heartbeat_loop()
    assert len(metas) == 2


def test_pointeuse_loop_registered_and_runs_worker():
    conf = cfg.AgentConfig("https://ts.exemple.fr", "", True, 30, 10, 24)
    r = runner_mod.AgentRunner(conf)
    assert isinstance(r._pointeuse_worker, PointeuseWorker)
    recus = []
    r._pointeuse_worker = SimpleNamespace(run=recus.append)
    r._pointeuse_loop()
    assert recus == [r._stop_event]
    noms = [nom for nom, _ in r._loops()]
    assert noms == ["truesight-heartbeat", "truesight-commands", "truesight-inventory",
                    "truesight-pointeuse"]
