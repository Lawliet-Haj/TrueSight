"""Logique d'envoi des pointages à Odoo — PURE : ni réseau, ni disque.

Reprise, sur des dictionnaires (sortie du programme de lecture :
{"user_id", "time", "verify", "state"}, dans l'ordre de la pointeuse), de la logique du
relais d'Odoo (mcm_pointage_zkteco/relais/relais_pointeuse.py). N'importe ni pyzk ni le
programme de lecture (GPL, à part).
"""
import hashlib
import json
from datetime import datetime, timedelta

FORMAT = "%Y-%m-%d %H:%M:%S"
LOT = 500


def _moment(record: dict) -> datetime:
    return datetime.strptime(record["time"], FORMAT)


def plausible(moment: datetime, debut: datetime, maintenant: datetime) -> bool:
    return debut <= moment <= maintenant + timedelta(minutes=5)


def premier_a_envoyer(records: list, reprise: datetime, maintenant: datetime) -> int:
    """Première synchronisation : n° du premier pointage daté de la date de reprise ou après."""
    for index, record in enumerate(records):
        if plausible(_moment(record), reprise, maintenant):
            return index + 1
    return len(records) + 1


def preparer(records: list, depart: int, debut: datetime, maintenant: datetime) -> list:
    """Les pointages à partir du n° `depart` (1 = premier de la pointeuse), avec, pour une
    heure fausse, l'heure juste du pointage d'avant et de celui d'après."""
    moments = [_moment(r) for r in records]
    bons = [plausible(m, debut, maintenant) for m in moments]
    lots = []
    precedent = None
    for index, record in enumerate(records):
        if bons[index]:
            precedent = moments[index]
        seq = index + 1
        if seq < depart:
            continue
        envoi = {"seq": seq, "user_id": str(record["user_id"]),
                 "time": moments[index].strftime(FORMAT),
                 "verify": int(record.get("verify") or 0),
                 "state": int(record.get("state") or 0)}
        if not bons[index]:
            suivant = next((moments[j] for j in range(index + 1, len(records)) if bons[j]), None)
            if precedent:
                envoi["after"] = precedent.strftime(FORMAT)
            if suivant:
                envoi["before"] = suivant.strftime(FORMAT)
        lots.append(envoi)
    return lots


def empreinte(records: list) -> str:
    """Empreinte des 10 premiers pointages : change si la pointeuse a été vidée/remplacée."""
    dix = [[r["user_id"], r["time"], r["state"]] for r in records[:10]]
    return hashlib.sha256(json.dumps(dix).encode("utf-8")).hexdigest()


def point_de_depart(records: list, last_seq: int, reprise: datetime, maintenant: datetime,
                    full_resend: bool) -> int:
    """N° du premier pointage à envoyer. Renvoi complet, rien reçu encore, ou pointeuse qui
    garde moins de pointages qu'avant : on repart de la date de reprise ; sinon, à la suite."""
    if full_resend or not last_seq or last_seq > len(records):
        return premier_a_envoyer(records, reprise, maintenant)
    return last_seq + 1


def construire_envois(serial: str, device_time: str, records: list, users: list,
                      punches: list) -> list:
    """Les corps de POST /sync : lots de 500 ; `last_seq` = n° du dernier pointage du lot ;
    le dernier lot porte `users` et `last_seq = len(records)` ; `record_count = len(records)`
    partout. Aucun pointage : un seul corps, `punches: []`."""
    corps = []
    for debut in range(0, max(len(punches), 1), LOT):
        lot = punches[debut:debut + LOT]
        dernier = debut + LOT >= len(punches)
        un = {"serial": serial, "device_time": device_time, "punches": lot,
              "last_seq": lot[-1]["seq"] if lot else len(records),
              "record_count": len(records)}
        if dernier:
            un["users"] = users
            un["last_seq"] = len(records)
        corps.append(un)
    return corps
