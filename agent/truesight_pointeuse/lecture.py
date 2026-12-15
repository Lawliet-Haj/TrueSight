"""Lecture d'une pointeuse ZKTeco avec pyzk 0.9 (GPL-2.0).

Aucun import de `truesight_agent`. Ne journalise rien : la Comm Key ne doit
jamais apparaître dans une sortie.
"""
import time
from datetime import datetime, timedelta

FORMAT = "%Y-%m-%d %H:%M:%S"
# Après une remise à l'heure, écart toléré pour la dire faite. Une pointeuse peut accuser
# réception de la commande sans changer son horloge : on relit donc l'heure. Sur une NOUVELLE
# connexion : la X628-C de Tana ne montre la nouvelle heure qu'à la connexion suivante (essai du
# 15/12/2026 ; relue dans la même connexion, elle passait à tort pour « sans effet »).
TOLERANCE_REMISE_S = 5


def _classer(exc, connecte=False):
    """Nature de l'erreur : refusée (Comm Key) / injoignable / autre.

    Une erreur réseau n'est « injoignable » que si la connexion n'a jamais été établie.
    Après `connect()`, une coupure ou un délai dépassé est une session coupée :
    « pointeuse_erreur » (spec § 6.3, pause de 5 min au lieu de 15)."""
    from zk.exception import ZKErrorConnection, ZKErrorResponse, ZKNetworkError

    if isinstance(exc, ZKErrorResponse) and "unauthenticated" in str(exc).lower():
        return "pointeuse_refuse"
    if not connecte and isinstance(
            exc, (ZKNetworkError, ZKErrorConnection, OSError, TimeoutError)):
        return "pointeuse_injoignable"
    return "pointeuse_erreur"


def _sortie_vide():
    return {
        "ok": False, "error_kind": None, "message": None,
        "serial": None, "device_name": None, "firmware": None, "platform": None,
        "device_time": None, "clock_offset_s": None, "clock_set": False,
        "clock_set_ignored": False,
        "record_count": None, "record_capacity": None, "user_count": None,
    }


def run(request, zk_factory=None, monotonic=time.monotonic):
    """Lit la pointeuse décrite par `request` et renvoie le compte rendu (dict)."""
    debut = monotonic()
    out = _sortie_vide()
    lecture = request.get("mode") == "lecture"
    conn = None
    connecte = False
    try:
        if zk_factory is None:
            from zk import ZK as zk_factory

        def ouvrir():
            return zk_factory(
                request["ip"], port=request.get("port", 4370),
                timeout=request.get("timeout_s", 10),
                password=request.get("comm_key", 0), ommit_ping=True,
            ).connect()

        conn = ouvrir()
        connecte = True
        out["serial"] = conn.get_serialnumber()
        out["device_name"] = conn.get_device_name()
        out["firmware"] = conn.get_firmware_version()
        out["platform"] = conn.get_platform()
        conn.read_sizes()
        out["record_count"] = conn.records
        out["record_capacity"] = conn.rec_cap
        out["user_count"] = conn.users
        if lecture:
            out["users"] = [
                {"user_id": str(u.user_id), "name": u.name} for u in conn.get_users()
            ]
            out["records"] = [
                {"user_id": str(r.user_id), "time": r.timestamp.strftime(FORMAT),
                 "verify": r.status, "state": r.punch}
                for r in conn.get_attendance()
            ]
        # L'heure se lit EN DERNIER : la lecture des pointages peut être longue.
        heure = conn.get_time()
        cible = request.get("target_device_time")
        if cible:
            juste = datetime.strptime(cible, FORMAT) + timedelta(seconds=monotonic() - debut)
            ecart = round((heure - juste).total_seconds())
            out["clock_offset_s"] = ecart
            if request.get("set_clock") and abs(ecart) > request.get("clock_threshold_s", 60):
                conn.set_time(juste.replace(microsecond=0))
                # L'accusé de réception ne prouve rien : on relit sur une nouvelle connexion,
                # et la remise n'est dite faite que si l'écart a disparu.
                # Une coupure ici ne fait pas perdre les pointages déjà lus : la remise n'est
                # alors dite ni faite ni ignorée, la lecture suivante mesurera l'écart.
                connecte = False
                try:
                    conn.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                relue = None
                try:
                    conn = ouvrir()
                    connecte = True
                    relue = conn.get_time()
                except Exception:  # noqa: BLE001
                    pass
                if relue is not None:
                    heure = relue
                    juste = datetime.strptime(cible, FORMAT) + timedelta(seconds=monotonic() - debut)
                    faite = abs((heure - juste).total_seconds()) <= TOLERANCE_REMISE_S
                    out["clock_set"] = faite
                    out["clock_set_ignored"] = not faite
        out["device_time"] = heure.strftime(FORMAT)
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001 - tout est rendu en JSON
        out["error_kind"] = _classer(exc, connecte)
        out["message"] = (str(exc) or type(exc).__name__)[:200]
    finally:
        if connecte:
            try:
                conn.disconnect()
            except Exception:  # noqa: BLE001 - ne masque pas le résultat
                pass
    return out
