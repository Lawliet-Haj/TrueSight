import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from truesight_agent.pointeuse import lecteur
from truesight_agent.pointeuse.lecteur import LecteurErreur, lire

REQ = {"ip": "10.0.0.5", "port": 4370, "comm_key": "SECRETKEY", "timeout_s": 10, "mode": "lecture"}


def test_lire_passes_request_on_stdin_not_argv():
    vu = {}

    def run(cmd, **kw):
        vu["cmd"], vu["kw"] = cmd, kw
        return SimpleNamespace(returncode=0, stdout='{"ok": false, "error_kind": "x"}', stderr="")

    assert lire(REQ, 30, run=run) == {"ok": False, "error_kind": "x"}
    assert "SECRETKEY" not in " ".join(vu["cmd"])
    assert json.loads(vu["kw"]["input"])["comm_key"] == "SECRETKEY"
    assert vu["kw"]["timeout"] == 30
    assert vu["kw"]["capture_output"] is True and vu["kw"]["encoding"] == "utf-8"


def test_helper_command(monkeypatch):
    monkeypatch.setattr(lecteur, "is_frozen", lambda: False)
    assert lecteur.helper_command() == [sys.executable, "-m", "truesight_pointeuse"]
    monkeypatch.setattr(lecteur, "is_frozen", lambda: True)
    monkeypatch.setattr(sys, "executable", r"C:\Agent\truesight-agent.exe")
    cmd = lecteur.helper_command()
    assert len(cmd) == 1 and cmd[0].endswith("truesight-pointeuse.exe") and "pointeuse" in cmd[0]


def _run_ns(**kw):
    return lambda cmd, **k: SimpleNamespace(**kw)


def test_lire_timeout_and_bad_json():
    def timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    def absent(cmd, **kw):
        raise FileNotFoundError("x")

    cas = [timeout, absent,
           _run_ns(returncode=2, stdout="", stderr="e"),
           _run_ns(returncode=0, stdout="pas json", stderr=""),
           _run_ns(returncode=0, stdout="[1]", stderr="")]
    for run in cas:
        with pytest.raises(LecteurErreur) as e:
            lire(REQ, 1, run=run)
        assert e.value.kind == "pointeuse_erreur"
        assert "SECRETKEY" not in str(e.value)


def test_lire_big_output_through_real_subprocess(tmp_path, monkeypatch):
    script = tmp_path / "faux.py"
    script.write_text(
        "import sys, json\n"
        "req = json.loads(sys.stdin.read())\n"
        "recs = [{'user_id': str(i), 'time': '2026-12-01 08:00:00', 'verify': 1, 'state': 0}\n"
        "        for i in range(100000)]\n"
        "sys.stdout.write(json.dumps({'ok': True, 'records': recs}))\n",
        encoding="utf-8")
    monkeypatch.setattr(lecteur, "helper_command", lambda: [sys.executable, str(script)])
    out = lire(REQ, 60)
    assert len(out["records"]) == 100_000


# --- Sortie d'erreur du programme : journal LOCAL seulement ------------------------
QUEUE = "x" * 1000 + "Traceback (most recent call last): cle 918273 FIN"


@pytest.mark.parametrize("cas", ["code_non_nul", "json_illisible"])
def test_stderr_tail_logged_locally_never_in_report(caplog, cas):
    import logging

    req = dict(REQ, comm_key=918273)
    sortie = '{"users": [{"user_id": "1", "name": "Rakoto Hery"}]'   # noms : jamais journalisés
    run = (_run_ns(returncode=3, stdout=sortie + "}", stderr=QUEUE) if cas == "code_non_nul"
           else _run_ns(returncode=0, stdout=sortie, stderr=QUEUE))
    with caplog.at_level(logging.INFO, logger="truesight.pointeuse"):
        with pytest.raises(LecteurErreur) as e:
            lire(req, 1, run=run)
    journal = caplog.text
    assert "FIN" in journal and "Traceback" in journal
    assert "x" * 300 not in journal                  # les ~300 derniers caractères seulement
    assert "918273" not in journal and "***" in journal
    assert "Rakoto" not in journal                   # la sortie standard n'est jamais écrite
    message = str(e.value)                           # part au serveur dans le compte rendu
    assert "FIN" not in message and "Traceback" not in message and "918273" not in message


def test_stderr_logging_without_comm_key_or_stderr(caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="truesight.pointeuse"):
        with pytest.raises(LecteurErreur):
            lire(dict(REQ, comm_key=0), 1, run=_run_ns(returncode=1, stdout="", stderr="ligne 10"))
        with pytest.raises(LecteurErreur):
            lire(REQ, 1, run=_run_ns(returncode=1, stdout="", stderr=None))
    assert "ligne 10" in caplog.text


def test_success_logs_nothing(caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="truesight.pointeuse"):
        lire(REQ, 1, run=_run_ns(returncode=0, stdout='{"ok": true}', stderr="WRN: missing user data"))
    assert caplog.text == ""
