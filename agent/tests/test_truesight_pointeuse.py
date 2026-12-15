"""Tests du programme de lecture `truesight_pointeuse` (faux objet ZK, aucune pointeuse)."""
import io
import json
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

RACINE = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, RACINE)

from zk.exception import ZKErrorConnection, ZKErrorResponse, ZKNetworkError  # noqa: E402

from truesight_pointeuse import __main__ as prog  # noqa: E402
from truesight_pointeuse.lecture import run  # noqa: E402

FMT = "%Y-%m-%d %H:%M:%S"
CIBLE = "2026-12-02 10:00:00"

REQ = {
    "ip": "10.0.0.5", "port": 4370, "comm_key": 1234, "timeout_s": 10,
    "mode": "lecture", "target_device_time": CIBLE,
    "set_clock": False, "clock_threshold_s": 60,
}


class FakeDevice:
    """L'horloge de la pointeuse, partagée par toutes les connexions qu'on lui ouvre.

    `remise` : « aussitot » (la nouvelle heure se lit dans la même connexion), « connexion
    suivante » (elle ne se lit qu'à la connexion d'après : X628-C de Tana, essai du 15/12/2026)
    ou « ignoree » (l'horloge ne bouge jamais).
    """

    def __init__(self, ecart_s=0, remise="aussitot"):
        self.time = datetime.strptime(CIBLE, FMT) + timedelta(seconds=ecart_s)
        self.remise = remise
        self.en_attente = None


class FakeConn:
    def __init__(self, ip, port=4370, timeout=60, password=0, ommit_ping=False,
                 device=None, connect_exc=None, read_exc=None):
        self.args = dict(ip=ip, port=port, timeout=timeout, password=password,
                         ommit_ping=ommit_ping)
        self.device = device or FakeDevice()
        self.connect_exc = connect_exc
        self.read_exc = read_exc
        self.time = self.device.time      # heure que CETTE connexion lit
        self.set_time_calls = []
        self.disconnected = 0
        self.users = 3
        self.records = 2
        self.rec_cap = 100000

    def connect(self):
        if self.connect_exc:
            raise self.connect_exc
        if self.device.en_attente is not None:   # appliquée à la connexion suivante
            self.device.time, self.device.en_attente = self.device.en_attente, None
        self.time = self.device.time
        return self

    def get_serialnumber(self): return "SN123"
    def get_device_name(self): return "K40"
    def get_firmware_version(self): return "Ver 6.60"
    def get_platform(self): return "ZEM560"

    def read_sizes(self):
        if self.read_exc:
            raise self.read_exc

    def get_users(self):
        return [SimpleNamespace(user_id=str(i), name="N%d" % i) for i in (1, 2, 3)]

    def get_attendance(self):
        return [
            SimpleNamespace(user_id="2", timestamp=datetime(2026, 12, 2, 8, 1, 2), status=1, punch=0),
            SimpleNamespace(user_id="1", timestamp=datetime(2026, 12, 1, 17, 0, 0), status=15, punch=1),
        ]

    def get_time(self): return self.time

    def set_time(self, t):
        self.set_time_calls.append(t)
        if self.device.remise == "aussitot":
            self.device.time = self.time = t
        elif self.device.remise == "connexion suivante":
            self.device.en_attente = t

    def disconnect(self):
        self.disconnected += 1


def factory(ecart_s=0, remise="aussitot", reconnect_exc=None, **kw):
    """Fabrique de connexions à UNE pointeuse ; `reconnect_exc` fait échouer la 2e connexion."""
    made = []
    device = FakeDevice(ecart_s, remise)

    def f(ip, **k):
        exc = reconnect_exc if made and reconnect_exc else kw.get("connect_exc")
        c = FakeConn(ip, **k, device=device, **{**kw, "connect_exc": exc})
        made.append(c)
        return c
    f.made = made
    f.device = device
    return f


def fixe(_=[0]):
    return lambda: 0.0


def test_lecture_returns_users_and_records_in_device_order():
    f = factory()
    out = run(REQ, zk_factory=f, monotonic=fixe())
    assert out["ok"] is True and out["error_kind"] is None
    assert out["serial"] == "SN123" and out["device_name"] == "K40"
    assert out["firmware"] == "Ver 6.60" and out["platform"] == "ZEM560"
    assert out["record_count"] == 2 and out["record_capacity"] == 100000
    assert out["user_count"] == 3
    assert out["users"][0] == {"user_id": "1", "name": "N1"}
    assert out["records"] == [
        {"user_id": "2", "time": "2026-12-02 08:01:02", "verify": 1, "state": 0},
        {"user_id": "1", "time": "2026-12-01 17:00:00", "verify": 15, "state": 1},
    ]
    assert out["device_time"] == CIBLE and out["clock_offset_s"] == 0
    assert out["clock_set"] is False
    assert f.made[0].args == dict(ip="10.0.0.5", port=4370, timeout=10,
                                  password=1234, ommit_ping=True)


def test_identification_has_counts_but_no_names_nor_records():
    out = run({**REQ, "mode": "identification"}, zk_factory=factory(), monotonic=fixe())
    assert "users" not in out and "records" not in out and out["user_count"] == 3
    assert out["ok"] is True and out["serial"] == "SN123"


def test_clock_not_set_by_default():
    f = factory(ecart_s=3600)
    out = run(REQ, zk_factory=f, monotonic=fixe())
    assert f.made[0].set_time_calls == []
    assert out["clock_offset_s"] == 3600 and out["clock_set"] is False


def test_clock_set_only_above_threshold():
    req = {**REQ, "set_clock": True}
    f = factory(ecart_s=30)
    out = run(req, zk_factory=f, monotonic=fixe())
    assert f.made[0].set_time_calls == [] and out["clock_set"] is False
    f = factory(ecart_s=-120)
    out = run(req, zk_factory=f, monotonic=fixe())
    assert len(f.made[0].set_time_calls) == 1 and out["clock_set"] is True
    assert f.made[0].set_time_calls[0] == datetime.strptime(CIBLE, FMT)
    assert out["clock_offset_s"] == -120
    assert out["device_time"] == CIBLE  # heure relue après la remise


def test_clock_reset_that_took_is_not_flagged_ignored():
    out = run({**REQ, "set_clock": True}, zk_factory=factory(ecart_s=-120), monotonic=fixe())
    assert out["clock_set"] is True and out["clock_set_ignored"] is False


def test_clock_reset_ignored_by_device_is_not_reported_done():
    # Une pointeuse qui accuse réception sans jamais changer son horloge, même relue sur une
    # nouvelle connexion.
    f = factory(ecart_s=-120, remise="ignoree")
    out = run({**REQ, "set_clock": True}, zk_factory=f, monotonic=fixe())
    assert len(f.made[0].set_time_calls) == 1
    assert out["ok"] is True
    assert out["clock_set"] is False and out["clock_set_ignored"] is True
    assert out["clock_offset_s"] == -120
    assert out["device_time"] == "2026-12-02 09:58:00"   # l'heure relue, inchangée


def test_clock_reset_seen_only_on_next_connection_is_reported_done():
    # Essai du 15/12/2026 sur la X628-C de Tana : relue dans la même connexion, l'heure n'a pas
    # bougé ; relue sur une nouvelle connexion, elle est juste. Le « sans effet » était faux.
    f = factory(ecart_s=-120, remise="connexion suivante")
    out = run({**REQ, "set_clock": True}, zk_factory=f, monotonic=fixe())
    assert out["ok"] is True
    assert out["clock_set"] is True and out["clock_set_ignored"] is False
    assert out["clock_offset_s"] == -120          # l'écart trouvé AVANT la remise
    assert out["device_time"] == CIBLE            # l'heure relue après la remise
    assert len(f.made) == 2                       # relue sur une nouvelle connexion…
    assert f.made[1].args == f.made[0].args       # …ouverte avec les mêmes réglages
    assert [c.disconnected for c in f.made] == [1, 1]
    assert len(out["records"]) == 2


def test_lost_reconnection_after_reset_keeps_the_reading():
    # Les pointages lus valent mieux que la preuve de la remise : une reconnexion ratée ne fait
    # pas échouer la lecture, et la remise n'est dite ni faite ni ignorée (la suivante le dira).
    f = factory(ecart_s=-120, remise="connexion suivante",
                reconnect_exc=ZKNetworkError("timed out"))
    out = run({**REQ, "set_clock": True}, zk_factory=f, monotonic=fixe())
    assert out["ok"] is True and out["error_kind"] is None
    assert len(out["records"]) == 2
    assert out["clock_set"] is False and out["clock_set_ignored"] is False
    assert out["clock_offset_s"] == -120
    assert out["device_time"] == "2026-12-02 09:58:00"   # la dernière heure vraiment lue
    assert f.made[0].disconnected == 1 and f.made[1].disconnected == 0


def test_no_reset_asked_means_nothing_ignored():
    out = run(REQ, zk_factory=factory(ecart_s=3600), monotonic=fixe())
    assert out["clock_set"] is False and out["clock_set_ignored"] is False


def test_elapsed_time_counts_in_offset():
    t = iter([100.0, 130.0])
    out = run(REQ, zk_factory=factory(), monotonic=lambda: next(t))
    assert out["clock_offset_s"] == -30


def test_unreachable_unauthenticated_and_other_errors():
    out = run(REQ, zk_factory=factory(connect_exc=ZKNetworkError("timed out")), monotonic=fixe())
    assert out["ok"] is False and out["error_kind"] == "pointeuse_injoignable"
    assert out["message"] == "timed out"
    out = run(REQ, zk_factory=factory(connect_exc=OSError("net")), monotonic=fixe())
    assert out["error_kind"] == "pointeuse_injoignable"
    out = run(REQ, zk_factory=factory(connect_exc=ZKErrorResponse("Unauthenticated")), monotonic=fixe())
    assert out["error_kind"] == "pointeuse_refuse"
    out = run(REQ, zk_factory=factory(read_exc=ZKErrorResponse("can't read sizes")), monotonic=fixe())
    assert out["error_kind"] == "pointeuse_erreur" and "sizes" in out["message"]
    out = run(REQ, zk_factory=factory(read_exc=ValueError("x")), monotonic=fixe())
    assert out["error_kind"] == "pointeuse_erreur"
    out = run(REQ, zk_factory=factory(connect_exc=ZKNetworkError("x")), monotonic=fixe())
    assert out["serial"] is None and out["clock_set"] is False and "records" not in out


def test_comm_key_never_in_output():
    out = run({**REQ, "comm_key": 987654}, zk_factory=factory(connect_exc=ZKErrorResponse("Unauthenticated")), monotonic=fixe())
    assert "987654" not in json.dumps(out)


def test_disconnect_always_called():
    f = factory()
    run(REQ, zk_factory=f, monotonic=fixe())
    assert f.made[0].disconnected == 1
    f = factory(read_exc=ValueError("x"))
    run(REQ, zk_factory=f, monotonic=fixe())
    assert f.made[0].disconnected == 1
    f = factory(connect_exc=ZKNetworkError("x"))
    run(REQ, zk_factory=f, monotonic=fixe())
    assert f.made[0].disconnected == 0  # jamais connecté


def test_main_reads_stdin_writes_one_json(monkeypatch):
    monkeypatch.setattr(prog, "run", lambda req: {"ok": True, "echo": req["ip"]})
    out = io.StringIO()
    code = prog.main([], stdin=io.StringIO(json.dumps(REQ)), stdout=out)
    assert code == 0
    assert json.loads(out.getvalue()) == {"ok": True, "echo": "10.0.0.5"}
    assert out.getvalue().count("\n") <= 1
    out = io.StringIO()
    assert prog.main([], stdin=io.StringIO("pas du json"), stdout=out) == 2
    assert prog.main([], stdin=io.StringIO("[1]"), stdout=io.StringIO()) == 2


def _main_avec_fake(monkeypatch, fake_cls_patch):
    from truesight_pointeuse import lecture

    f = factory()

    def run_fake(req):
        return lecture.run(req, zk_factory=f, monotonic=fixe())

    monkeypatch.setattr(prog, "run", run_fake)
    fake_cls_patch(FakeConn)
    out = io.StringIO()
    code = prog.main([], stdin=io.StringIO(json.dumps(REQ)), stdout=out)
    return code, out.getvalue()


def test_pyzk_prints_do_not_pollute_stdout(monkeypatch, capsys):
    def patch(cls):
        def get_users(self):
            print("WRN: missing user data")
            return []
        monkeypatch.setattr(cls, "get_users", get_users)

    code, texte = _main_avec_fake(monkeypatch, patch)
    assert code == 0
    assert json.loads(texte)["ok"] is True  # le JSON seul dans la sortie fournie
    assert capsys.readouterr().out == ""  # le print est parti ailleurs (stderr)


def test_non_ascii_names_roundtrip_in_ascii_output(monkeypatch):
    def patch(cls):
        monkeypatch.setattr(cls, "get_users", lambda self: [
            SimpleNamespace(user_id="1", name="\u738b\u00e9")])

    code, texte = _main_avec_fake(monkeypatch, patch)
    assert code == 0
    texte.encode("ascii")  # pur ASCII : insensible à la page de code
    assert json.loads(texte)["users"][0]["name"] == "\u738b\u00e9"


def test_network_error_after_connection_is_a_session_error():
    # Spec § 6.3 : une session coupée est une « pointeuse_erreur » (pause de 5 min) ;
    # seule une connexion impossible est « pointeuse_injoignable ».
    import socket

    apres = (ZKNetworkError("timed out"), OSError("reset"), socket.timeout("timed out"),
             TimeoutError(), ZKErrorConnection("instance are not connected."))
    for exc in apres:
        out = run(REQ, zk_factory=factory(read_exc=exc), monotonic=fixe())
        assert out["error_kind"] == "pointeuse_erreur", exc
    for exc in (ZKNetworkError("timed out"), OSError("net"), socket.timeout("t"),
                TimeoutError(), ZKErrorConnection("x")):
        out = run(REQ, zk_factory=factory(connect_exc=exc), monotonic=fixe())
        assert out["error_kind"] == "pointeuse_injoignable", exc
    out = run(REQ, zk_factory=factory(read_exc=ZKErrorResponse("Unauthenticated")),
              monotonic=fixe())
    assert out["error_kind"] == "pointeuse_refuse"
