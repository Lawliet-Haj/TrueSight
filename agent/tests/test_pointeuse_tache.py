"""Exécution d'une tâche de pointeuse : faux programme de lecture, faux Odoo, fausse horloge.

Aucun réseau, aucune pointeuse réelle.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from truesight_agent.pointeuse import envoi
from truesight_agent.pointeuse.lecteur import LecteurErreur
from truesight_agent.pointeuse.odoo import OdooErreur
from truesight_agent.pointeuse.tache import executer

JETON = "jeton-odoo-ultra-secret"
CLE = 918273
NOMS = ["Rakotomalala Hery", "Randriamanana Voahangy"]
T0 = datetime(2026, 12, 2, 9, 0, 0, tzinfo=timezone.utc)   # fin de réservation : 09:04:00
CLES = {"ok", "error_kind", "message", "serial", "device_name", "firmware", "record_count",
        "user_count", "record_capacity", "fingerprint", "full_resend", "sent", "created",
        "already", "anomalies", "bad_clock", "clock_offset_s", "clock_set", "duration_s"}


class Horloge:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def avancer(self, secondes):
        self.t += timedelta(seconds=secondes)


def monotone(*valeurs):
    it = iter(valeurs)
    return lambda: next(it)


def tache_sync(**kw):
    job = {"job_id": "j-1", "kind": "sync", "pointeuse_id": "p-1", "name": "Tana",
           "ip": "10.216.1.21", "port": 4370, "comm_key": CLE,
           "odoo_url": "https://odoo.exemple.fr", "odoo_token": JETON,
           "set_clock": False, "clock_threshold_s": 60, "deadline": "2026-12-02T09:04:00Z",
           "previous_fingerprint": None, "previous_record_count": None}
    job.update(kw)
    return job


def tache_test(**kw):
    job = tache_sync(kind="test", **kw)
    del job["odoo_url"], job["odoo_token"]
    return job


def pointages(n, debut=datetime(2026, 11, 20, 8, 0, 0)):
    return [{"user_id": str(1 + i % 2), "time": (debut + timedelta(minutes=i)).strftime(envoi.FORMAT),
             "verify": 1, "state": i % 2} for i in range(n)]


def lecture(records, **kw):
    out = {"ok": True, "error_kind": None, "message": None, "serial": "CKXX123",
           "device_name": "X628-C", "firmware": "Ver 6.60", "platform": "ZEM560",
           "device_time": "2026-12-02 12:00:05", "clock_offset_s": 5, "clock_set": False,
           "record_count": len(records), "record_capacity": 100000, "user_count": 2,
           "users": [{"user_id": "1", "name": NOMS[0]}, {"user_id": "2", "name": NOMS[1]}],
           "records": records}
    out.update(kw)
    return out


class FauxLire:
    def __init__(self, reponse=None, erreur=None):
        self.reponse, self.erreur, self.demandes = reponse, erreur, []

    def __call__(self, request, timeout_s, run=None):
        self.demandes.append((request, timeout_s))
        if self.erreur:
            raise self.erreur
        return self.reponse


LIMITE = datetime(2026, 12, 2, 9, 3, 30, tzinfo=timezone.utc)   # deadline - 30 s


class FauxOdoo:
    def __init__(self, last_seq=0, erreur_hello=None, erreur_sync=None, apres_sync=None,
                 erreur_au_lot=1, horloge=None, **hello):
        self.bonjour = {"ok": True, "import_from": "2026-11-01",
                        "target_device_time": "2026-12-02 12:00:00", "last_seq": last_seq,
                        "serial": "CKXX123"}
        self.bonjour.update(hello)
        self.erreur_hello, self.erreur_sync, self.apres_sync = erreur_hello, erreur_sync, apres_sync
        self.erreur_au_lot, self.horloge = erreur_au_lot, horloge
        self.envois, self.fabrique_avec = [], []
        self.delais = []    # (appel, délai reçu, temps restant avant la limite à l'appel)

    def usine(self, url, token, **kw):
        self.fabrique_avec.append((url, token))
        return self

    def _noter(self, appel, timeout):
        reste = (LIMITE - self.horloge()).total_seconds() if self.horloge else None
        self.delais.append((appel, timeout, reste))

    def hello(self, timeout=None):
        self._noter("hello", timeout)
        if self.erreur_hello:
            raise self.erreur_hello
        return dict(self.bonjour)

    def sync(self, body, timeout=None):
        self._noter("sync", timeout)
        self.envois.append(body)
        if self.erreur_sync and len(self.envois) >= self.erreur_au_lot:
            raise self.erreur_sync
        if self.apres_sync:
            self.apres_sync()
        n = len(body["punches"])
        return {"ok": True, "created": n - 1 if n else 0, "already": 1 if n else 0, "done": n,
                "anomalies": 2, "bad_clock": 1, "duplicates": 0, "unknown_numbers": ["99"]}


def lancer(job, lire, odoo=None, horloge=None, mono=None):
    def usine_interdite(*a, **kw):
        raise AssertionError("Odoo ne doit pas être appelé")
    return executer(job, now=horloge or Horloge(), lire=lire,
                    odoo_factory=odoo.usine if odoo else usine_interdite,
                    monotonic=mono or monotone(100.0, 102.5))


def test_sync_job_happy_path():
    records = pointages(10)
    lire, odoo = FauxLire(lecture(records)), FauxOdoo(last_seq=7)
    rapport = lancer(tache_sync(), lire, odoo)

    assert set(rapport) == CLES
    assert rapport["ok"] is True and rapport["error_kind"] is None and rapport["message"] is None
    assert odoo.fabrique_avec == [("https://odoo.exemple.fr", JETON)]
    (demande, delai), = lire.demandes
    assert demande == {"ip": "10.216.1.21", "port": 4370, "comm_key": CLE, "timeout_s": 10,
                       "mode": "lecture", "target_device_time": "2026-12-02 12:00:00",
                       "set_clock": False, "clock_threshold_s": 60}
    assert delai == pytest.approx(210)          # 09:04:00 - 30 s - 09:00:00
    corps, = odoo.envois                        # last_seq repris : 8, 9, 10
    assert [p["seq"] for p in corps["punches"]] == [8, 9, 10]
    assert corps["serial"] == "CKXX123" and corps["device_time"] == "2026-12-02 12:00:05"
    assert corps["last_seq"] == 10 and corps["record_count"] == 10
    assert [u["name"] for u in corps["users"]] == NOMS
    assert rapport["sent"] == 3 and rapport["created"] == 2 and rapport["already"] == 1
    assert rapport["anomalies"] == 2 and rapport["bad_clock"] == 1
    assert rapport["fingerprint"] == envoi.empreinte(records) and rapport["full_resend"] is False
    assert (rapport["serial"], rapport["device_name"], rapport["firmware"]) == (
        "CKXX123", "X628-C", "Ver 6.60")
    assert (rapport["record_count"], rapport["user_count"], rapport["record_capacity"]) == (
        10, 2, 100000)
    assert rapport["clock_offset_s"] == 5 and rapport["clock_set"] is False
    assert rapport["duration_s"] == pytest.approx(2.5)
    assert [(appel, delai) for appel, delai, _ in odoo.delais] == [("hello", 60), ("sync", 60)]


def test_odoo_calls_bounded_by_time_left():
    horloge = Horloge(datetime(2026, 12, 2, 9, 2, 50, tzinfo=timezone.utc))   # 40 s avant la limite
    odoo = FauxOdoo(horloge=horloge, apres_sync=lambda: horloge.avancer(15))
    lire = FauxLire(lecture(pointages(1200)))
    rapport = lancer(tache_sync(), lire, odoo, horloge=horloge)
    assert rapport["ok"] is True and rapport["sent"] == 1200
    assert [(appel, round(delai)) for appel, delai, _ in odoo.delais] == [
        ("hello", 40), ("sync", 40), ("sync", 25), ("sync", 10)]
    assert all(0 < delai <= reste for _, delai, reste in odoo.delais)
    assert lire.demandes[0][1] == pytest.approx(40)


def test_sync_job_asks_clock_reset_only_when_job_says_so():
    lire = FauxLire(lecture(pointages(2), clock_set=True, clock_offset_s=-75))
    rapport = lancer(tache_sync(set_clock=True, clock_threshold_s=45), lire, FauxOdoo(last_seq=2))
    demande = lire.demandes[0][0]
    assert demande["set_clock"] is True and demande["clock_threshold_s"] == 45
    assert rapport["clock_set"] is True and rapport["clock_offset_s"] == -75


def test_sync_without_new_punch_still_sends_users():
    lire, odoo = FauxLire(lecture(pointages(4))), FauxOdoo(last_seq=4)
    rapport = lancer(tache_sync(), lire, odoo)
    corps, = odoo.envois
    assert corps["punches"] == [] and corps["last_seq"] == 4 and "users" in corps
    assert rapport["ok"] is True and rapport["sent"] == 0


def _odoo_qui_fuit():
    return FauxOdoo(erreur_sync=RuntimeError("Authorization: Bearer " + JETON))


def _records_heure_illisible():
    records = pointages(3)
    records[1]["time"] = "2026-13-45 99:99:99"
    return records


@pytest.mark.parametrize("cas", ["reussite", "heure_illisible", "exception_odoo", "usine_cassee"])
def test_report_never_contains_secrets_or_names(cas):
    records = _records_heure_illisible() if cas == "heure_illisible" else pointages(6)
    lire = FauxLire(lecture(records))
    odoo = _odoo_qui_fuit() if cas == "exception_odoo" else FauxOdoo()
    if cas == "usine_cassee":
        odoo.usine = lambda url, token, **kw: (_ for _ in ()).throw(ValueError(token))
    rapport = lancer(tache_sync(), lire, odoo)

    assert set(rapport) == CLES
    if cas == "reussite":
        assert rapport["ok"] is True
    else:
        assert rapport["ok"] is False and rapport["error_kind"] == "pointeuse_erreur"
        assert rapport["message"]
    texte = json.dumps(rapport, ensure_ascii=False)
    interdits = [JETON, str(CLE)] + NOMS + [r["time"] for r in records]
    assert [x for x in interdits if x in texte] == []
    # Le jeton ne part jamais au programme de lecture.
    for demande, _ in lire.demandes:
        assert JETON not in json.dumps(demande)


@pytest.mark.parametrize("precedent", [
    {"previous_fingerprint": "une-autre-empreinte"},
    {"previous_record_count": 12},
])
def test_full_resend_on_fingerprint_change(precedent):
    records = pointages(10)
    lire, odoo = FauxLire(lecture(records)), FauxOdoo(last_seq=10)
    rapport = lancer(tache_sync(**precedent), lire, odoo)
    corps, = odoo.envois
    assert rapport["ok"] is True and rapport["full_resend"] is True
    assert [p["seq"] for p in corps["punches"]] == list(range(1, 11))
    assert rapport["sent"] == 10


def test_no_full_resend_when_same_fingerprint_and_count():
    records = pointages(10)
    lire, odoo = FauxLire(lecture(records)), FauxOdoo(last_seq=10)
    rapport = lancer(tache_sync(previous_fingerprint=envoi.empreinte(records),
                                previous_record_count=10), lire, odoo)
    assert rapport["full_resend"] is False and rapport["sent"] == 0


def test_odoo_unreachable_reported():
    lire = FauxLire(lecture(pointages(3)))
    odoo = FauxOdoo(erreur_hello=OdooErreur("odoo_injoignable", "Odoo est injoignable (ConnectionError)"))
    rapport = lancer(tache_sync(), lire, odoo)
    assert rapport["ok"] is False and rapport["error_kind"] == "odoo_injoignable"
    assert rapport["message"] == "Odoo est injoignable (ConnectionError)"
    assert lire.demandes == []


def test_odoo_refusal_on_sync_reported():
    lire = FauxLire(lecture(pointages(3)))
    odoo = FauxOdoo(erreur_sync=OdooErreur("odoo_refuse", "Odoo a refusé la demande (HTTP 409, wrong_device)"))
    rapport = lancer(tache_sync(), lire, odoo)
    assert rapport["ok"] is False and rapport["error_kind"] == "odoo_refuse"
    assert "wrong_device" in rapport["message"]
    assert rapport["sent"] == 0 and rapport["serial"] == "CKXX123"


def test_sync_job_without_token_is_a_setting_error():
    lire = FauxLire(lecture(pointages(3)))
    rapport = lancer(tache_sync(odoo_token=None), lire, FauxOdoo())
    assert rapport["ok"] is False and rapport["error_kind"] == "odoo_refuse"
    assert lire.demandes == []


def test_unreadable_hello_reported():
    lire = FauxLire(lecture(pointages(3)))
    rapport = lancer(tache_sync(), lire, FauxOdoo(import_from=False))
    assert rapport["ok"] is False and rapport["error_kind"] == "pointeuse_erreur"
    assert "Odoo" in rapport["message"]
    assert lire.demandes == []


def test_lecteur_error_reported():
    sortie = lecture([], ok=False, error_kind="pointeuse_injoignable", message="timed out",
                     serial=None, device_name=None, firmware=None, record_count=None,
                     user_count=None, record_capacity=None, clock_offset_s=None)
    del sortie["users"], sortie["records"]
    odoo = FauxOdoo()
    rapport = lancer(tache_sync(), FauxLire(sortie), odoo)
    assert rapport["ok"] is False and rapport["error_kind"] == "pointeuse_injoignable"
    assert rapport["message"] == "timed out"
    assert odoo.envois == []


def test_reading_program_failure_reported():
    lire = FauxLire(erreur=LecteurErreur("pointeuse_erreur", "Programme de lecture introuvable"))
    rapport = lancer(tache_sync(), lire, FauxOdoo())
    assert rapport["ok"] is False and rapport["error_kind"] == "pointeuse_erreur"
    assert rapport["message"] == "Programme de lecture introuvable"


def test_reading_without_records_is_an_error():
    sortie = lecture([])
    del sortie["records"]
    odoo = FauxOdoo(last_seq=50)
    rapport = lancer(tache_sync(), FauxLire(sortie), odoo)
    assert rapport["ok"] is False and rapport["error_kind"] == "pointeuse_erreur"
    assert "programme de lecture" in rapport["message"]
    assert odoo.envois == []


def test_test_job_identification_only():
    sortie = {"ok": True, "error_kind": None, "message": None, "serial": "CKXX123",
              "device_name": "X628-C", "firmware": "Ver 6.60", "platform": "ZEM560",
              "device_time": "2026-12-02 12:00:05", "clock_offset_s": None, "clock_set": False,
              "record_count": 70525, "record_capacity": 100000, "user_count": 41}
    lire = FauxLire(sortie)
    rapport = lancer(tache_test(set_clock=True), lire)      # usine Odoo interdite
    (demande, delai), = lire.demandes
    assert demande["mode"] == "identification"
    assert demande["target_device_time"] is None and demande["set_clock"] is False
    assert demande["comm_key"] == CLE and demande["timeout_s"] == 10
    assert set(rapport) == CLES
    assert rapport["ok"] is True and rapport["serial"] == "CKXX123"
    assert (rapport["record_count"], rapport["record_capacity"], rapport["user_count"]) == (
        70525, 100000, 41)
    assert rapport["fingerprint"] is None and rapport["sent"] is None


def test_deadline_reached_between_lots():
    horloge = Horloge()
    records = pointages(1200)
    odoo = FauxOdoo(apres_sync=lambda: horloge.avancer(211))   # 09:03:31 après le 1er lot
    rapport = lancer(tache_sync(), FauxLire(lecture(records)), odoo, horloge=horloge)
    assert len(odoo.envois) == 1
    assert rapport["ok"] is False and rapport["error_kind"] == "pointeuse_erreur"
    assert "délai" in rapport["message"].lower()
    assert rapport["sent"] == 500 and rapport["created"] == 499
    # Le serveur garde la progression d'un échec (R6) : empreinte et nombre sont rendus.
    assert rapport["fingerprint"] == envoi.empreinte(records)
    assert rapport["record_count"] == 1200


def test_odoo_error_after_some_lots_keeps_progress():
    records = pointages(1200)
    odoo = FauxOdoo(erreur_sync=OdooErreur("odoo_injoignable", "Odoo ne répond pas (délai dépassé)"),
                    erreur_au_lot=2)
    rapport = lancer(tache_sync(previous_fingerprint="ancienne"), FauxLire(lecture(records)), odoo)
    assert len(odoo.envois) == 2
    assert rapport["ok"] is False and rapport["error_kind"] == "odoo_injoignable"
    assert rapport["sent"] == 500 and rapport["created"] == 499
    assert rapport["fingerprint"] == envoi.empreinte(records)
    assert rapport["record_count"] == 1200 and rapport["full_resend"] is True


def test_no_time_left_nothing_is_started():
    lire, odoo = FauxLire(lecture(pointages(3))), FauxOdoo()
    rapport = lancer(tache_sync(), lire, odoo,
                     horloge=Horloge(datetime(2026, 12, 2, 9, 3, 31, tzinfo=timezone.utc)))
    assert rapport["ok"] is False and rapport["error_kind"] == "pointeuse_erreur"
    assert "délai" in rapport["message"].lower()
    assert lire.demandes == [] and odoo.fabrique_avec == []


def test_unknown_kind_reported():
    rapport = lancer(tache_sync(kind="effacer"), FauxLire(lecture([])))
    assert rapport["ok"] is False and rapport["error_kind"] == "pointeuse_erreur"
