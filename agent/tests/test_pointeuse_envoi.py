"""Tests de la logique d'envoi des pointages à Odoo (pure, sans réseau ni disque)."""
import os
import sys
from datetime import datetime, timedelta

RACINE = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, RACINE)

from truesight_agent.pointeuse import envoi  # noqa: E402

F = envoi.FORMAT
MAINTENANT = datetime(2026, 12, 2, 12, 0, 0)
REPRISE = datetime(2026, 12, 1)
DEBUT = REPRISE - timedelta(days=1)


def rec(heure, uid="7", verify=1, state=0):
    return {"user_id": uid, "time": heure.strftime(F), "verify": verify, "state": state}


def serie(n, depart=datetime(2026, 12, 1, 8, 0, 0)):
    return [rec(depart + timedelta(minutes=i)) for i in range(n)]


def test_first_sync_starts_at_import_date():
    records = [rec(datetime(2026, 10, 1, 8)), rec(datetime(2026, 11, 20, 8)),
               rec(datetime(2026, 12, 1, 8)), rec(datetime(2026, 12, 2, 8))]
    # plausible : reprise (1er déc.) ou après... les deux premiers sont avant
    assert envoi.premier_a_envoyer(records, REPRISE, MAINTENANT) == 3
    assert envoi.premier_a_envoyer([], REPRISE, MAINTENANT) == 1
    assert envoi.premier_a_envoyer(records[:2], REPRISE, MAINTENANT) == 3


def test_resume_after_last_seq():
    records = serie(10)
    assert envoi.point_de_depart(records, 7, REPRISE, MAINTENANT, False) == 8


def test_memory_shrank_restarts():
    records = serie(10)
    assert envoi.point_de_depart(records, 12, REPRISE, MAINTENANT, False) == \
        envoi.premier_a_envoyer(records, REPRISE, MAINTENANT)
    assert envoi.point_de_depart(records, 0, REPRISE, MAINTENANT, False) == 1


def test_full_resend_when_fingerprint_changed():
    records = serie(10)
    assert envoi.point_de_depart(records, 7, REPRISE, MAINTENANT, True) == 1


def test_bad_clock_gets_after_and_before():
    bon1 = rec(datetime(2026, 12, 2, 8))
    faux = rec(datetime(2032, 1, 1, 0))
    bon2 = rec(datetime(2026, 12, 2, 9))
    out = envoi.preparer([bon1, faux, bon2], 1, DEBUT, MAINTENANT)
    assert [p["seq"] for p in out] == [1, 2, 3]
    assert "after" not in out[0] and "before" not in out[0]
    assert out[1]["after"] == bon1["time"] and out[1]["before"] == bon2["time"]
    assert set(out[1]) == {"seq", "user_id", "time", "verify", "state", "after", "before"}
    # départ au milieu : seq filtrés mais le contexte avant reste connu
    out = envoi.preparer([bon1, faux, bon2], 2, DEBUT, MAINTENANT)
    assert [p["seq"] for p in out] == [2, 3]
    assert out[0]["after"] == bon1["time"]


def test_lots_of_500_users_in_last():
    records = serie(1201)
    punches = envoi.preparer(records, 1, DEBUT, MAINTENANT)
    users = [{"user_id": "7", "name": "A"}]
    corps = envoi.construire_envois("SN1", "2026-12-02 12:00:00", records, users, punches)
    assert [len(c["punches"]) for c in corps] == [500, 500, 201]
    assert [c["last_seq"] for c in corps] == [500, 1000, 1201]
    assert ["users" in c for c in corps] == [False, False, True]
    assert corps[2]["users"] == users
    assert all(c["record_count"] == 1201 for c in corps)
    assert all(c["serial"] == "SN1" and c["device_time"] == "2026-12-02 12:00:00"
               for c in corps)


def test_no_punch_still_one_body():
    records = serie(3)
    users = [{"user_id": "7", "name": "A"}]
    corps = envoi.construire_envois("SN1", "2026-12-02 12:00:00", records, users, [])
    assert len(corps) == 1
    assert corps[0]["punches"] == [] and corps[0]["users"] == users
    assert corps[0]["last_seq"] == 3 and corps[0]["record_count"] == 3


def test_exact_multiple_of_lot():
    records = serie(1000)
    punches = envoi.preparer(records, 1, DEBUT, MAINTENANT)
    corps = envoi.construire_envois("S", "2026-12-02 12:00:00", records, [], punches)
    assert [len(c["punches"]) for c in corps] == [500, 500]
    assert [c["last_seq"] for c in corps] == [500, 1000]
    assert "users" not in corps[0] and corps[1]["users"] == []


def test_empreinte_stable_and_sensitive():
    a = serie(15)
    b = serie(15)
    assert envoi.empreinte(a) == envoi.empreinte(b)
    assert len(envoi.empreinte(a)) == 64
    b[0] = rec(datetime(2026, 12, 1, 7, 59))
    assert envoi.empreinte(a) != envoi.empreinte(b)
    # seuls les 10 premiers comptent
    c = serie(15)
    c[12] = rec(datetime(2026, 1, 1))
    assert envoi.empreinte(a) == envoi.empreinte(c)
