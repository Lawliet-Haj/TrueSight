"""Blueprint API agent (cf. SPEC §2).

Tous les endpoints sont sous ``/api/v1``. Auth ``Bearer <agent_token>`` sauf
``/enroll`` (qui s'appuie sur le ``enrollment_token`` partagé dans le corps).
"""
import ipaddress
import time
import uuid
from collections import defaultdict
from datetime import date, timedelta, timezone
from threading import Lock

from flask import Blueprint, current_app, g, jsonify, request

from . import wake
from .extensions import db
from .models import (
    Agent,
    AgentSecurity,
    AgentServices,
    Command,
    CommandResult,
    HardwareInventory,
    Metric,
    RemoteSession,
    Site,
    SoftwareInventory,
    User,
)
from .models import utcnow
from .pointeuse_scheduler import handle_report, jobs_for_agent
from .security import (
    agent_required,
    agent_required_by_command,
    generate_agent_token,
    hash_token,
)

# Durée de validité de l'appariement d'une session de bureau à distance.
# Au-delà, une session encore « requested » est considérée expirée (REMOTE.md §7).
# Aligné sur PAIRING_TTL_SECONDS du relais (120 s) : la connexion wss de l'agent
# peut être lente/instable depuis certains postes (timeouts + ré-essais) ; on lui
# laisse plus de temps pour s'apparier avant d'expirer la session côté signalisation.
REMOTE_SESSION_TTL_SECONDS = 120

# Au-delà de cette durée, une session encore marquée « active » est considérée
# comme une ligne ORPHELINE (relais tombé en pleine session : personne ne l'a
# passée à « ended »). Elle ne doit plus bloquer l'auto-update. Alignée sur le
# garde-fou de l'agent (_MAX_SESSION_SECONDS = 1 h dans remote/session.py).
LIVE_SESSION_MAX_SECONDS = 3600

bp = Blueprint("api_agent", __name__, url_prefix="/api/v1")


# --------------------------------------------------------------------------
# Rate-limiting mémoire simple sur /enroll (anti-bruteforce du token partagé)
# --------------------------------------------------------------------------
# Valeurs de repli si la config n'est pas lisible (hors contexte applicatif).
_ENROLL_WINDOW_SECONDS = 60
_ENROLL_MAX_ATTEMPTS = 20
_enroll_hits: dict[str, list[float]] = defaultdict(list)
_enroll_lock = Lock()


def _enroll_rate_limited(ip: str) -> bool:
    """Renvoie True si l'IP a dépassé le quota d'appels à /enroll sur la fenêtre glissante.

    Les bornes viennent de la CONFIG (ENROLL_RATE_*) : lors d'un déploiement de
    masse, tout un site sort par une seule IP publique et le quota par défaut
    (20/min) rejette les postes en 429. On peut donc l'ouvrir le temps de la
    campagne, puis le resserrer, sans redéployer d'agent.
    ``0`` désactive complètement la limite.
    """
    window = float(current_app.config.get("ENROLL_RATE_WINDOW_SECONDS", _ENROLL_WINDOW_SECONDS) or _ENROLL_WINDOW_SECONDS)
    maximum = int(current_app.config.get("ENROLL_RATE_MAX_ATTEMPTS", _ENROLL_MAX_ATTEMPTS) or 0)
    if maximum <= 0:
        return False
    now = time.monotonic()
    with _enroll_lock:
        hits = _enroll_hits[ip]
        # Purge des hits hors fenêtre.
        cutoff = now - window
        hits[:] = [t for t in hits if t > cutoff]
        if len(hits) >= maximum:
            return True
        hits.append(now)
        return False


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _json_body() -> dict:
    """Récupère le corps JSON de la requête, ou {} si absent/invalide."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _parse_install_date(value):
    """Convertit une date ISO (YYYY-MM-DD) en objet date, tolérant aux valeurs absentes."""
    if not value:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def _to_decimal_str(value):
    """Normalise une valeur numérique pour les colonnes Numeric (ou None)."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ws_base_url() -> str:
    """Construit la base WebSocket (ws:// ou wss://) depuis l'URL d'hôte de la requête.

    ``request.host_url`` tient compte du scheme/host externes grâce à ProxyFix
    (X-Forwarded-Proto / X-Forwarded-Host). On dérive ws<->http : https→wss,
    http→ws (cf. CONTRAT REMOTE).
    """
    base = request.host_url.rstrip("/")  # ex. "https://parc.medicofi.fr"
    if base.startswith("https://"):
        return "wss://" + base[len("https://"):]
    if base.startswith("http://"):
        return "ws://" + base[len("http://"):]
    return base


def _remote_session_for_agent(agent: Agent, ws_path: str) -> dict | None:
    """Renvoie le champ ``remote_session`` pour un agent, ou None.

    Sélectionne la session ``requested`` la plus récente de l'agent. Si elle a
    dépassé le TTL d'appariement (~60 s), elle est marquée ``expired`` et on
    renvoie None. Sinon on renvoie {session_id, token, ws_url, kind, shell} où
    ``ws_url`` pointe vers ``ws_path`` (côté agent : ``/ws/remote/agent``).
    L'agent lit ``kind`` pour décider entre capture écran ('remote') et terminal
    interactif ('terminal'), et ``shell`` indique le shell à lancer dans ce dernier cas.

    Le jeton en clair provient du cache mémoire (la base ne stocke que le hash) ;
    s'il n'est plus disponible (ex. redémarrage worker), la session est inexploitable
    → on la marque ``expired`` et on renvoie None.
    """
    from .security import pop_session_token, forget_session_token

    sess = (
        db.session.query(RemoteSession)
        .filter(RemoteSession.agent_id == agent.id, RemoteSession.status == "requested")
        .order_by(RemoteSession.requested_at.desc())
        .first()
    )
    if sess is None:
        return None

    requested_at = sess.requested_at
    if requested_at is not None and requested_at.tzinfo is None:
        requested_at = requested_at.replace(tzinfo=timezone.utc)

    # Expiration au-delà du TTL d'appariement.
    if requested_at is None or (utcnow() - requested_at) > timedelta(
        seconds=REMOTE_SESSION_TTL_SECONDS
    ):
        sess.status = "expired"
        db.session.commit()
        forget_session_token(sess.id)
        return None

    token = pop_session_token(sess.id)
    if not token:
        # Jeton en clair perdu (worker redémarré) : session inexploitable.
        sess.status = "expired"
        db.session.commit()
        forget_session_token(sess.id)
        return None

    return {
        "session_id": str(sess.id),
        "token": token,
        "ws_url": f"{_ws_base_url()}{ws_path}?token={token}",
        "kind": sess.kind,
        "shell": sess.shell,
        # Qui prend la main : l'agent l'affiche dans un bandeau sur le poste, pour
        # que la personne présente devant l'écran sache QUI le regarde.
        "operator": _operator_label(sess),
    }


def _operator_label(sess: RemoteSession) -> str:
    """Nom de l'administrateur à l'origine de la session (vide si inconnu)."""
    if sess.admin_user_id is None:
        return ""
    user = db.session.get(User, sess.admin_user_id)
    return (user.email if user is not None else "") or ""


def _find_agent_for_enroll(machine_id: str, hardware_id: str | None,
                           hostname: str | None) -> Agent | None:
    """Retrouve l'enregistrement du poste qui s'enrôle, ou None s'il est nouveau.

    La clé historique est ``machine_id`` (le MachineGuid du registre). Problème :
    ce GUID est **dupliqué par un clonage de disque sans sysprep**. Constaté le
    02/09/2026 : tout un lot de machines identiques partageait le GUID
    ``a4d88cf6-…`` ; comme chaque enrôlement fait tourner le jeton, chacune
    invalidait celui des autres — 1702 enrôlements en 24 h, 1428 refus en 2 h.

    ``hardware_id`` (UUID SMBIOS / série BIOS) diffère bien entre ces machines :
    c'est donc LUI qui fait l'identité quand il est disponible. Ordre :

      1. empreinte connue → cet enregistrement, **où qu'il soit** (y compris sous
         un ``machine_id`` dérivé, cf. plus bas) ;
      2. sinon, enregistrement de ce MachineGuid encore SANS empreinte : c'est un
         poste enrôlé avant cette évolution, il l'adopte ;
      3. agent sans empreinte (version antérieure, ou WMI hors service sur le
         poste) : on ne lui rend qu'un enregistrement lui aussi SANS empreinte —
         sinon il volerait le jeton d'un voisin déjà identifié. On accepte le
         MachineGuid nu comme la forme dérivée de son nom d'hôte.

    Sinon None : c'est une autre machine → nouvel enregistrement, avec un
    ``machine_id`` dérivé puisque la colonne est UNIQUE.
    """
    agents = db.session.query(Agent)
    if hardware_id:
        found = (
            agents.filter(Agent.hardware_id == hardware_id)
            .order_by(Agent.enrolled_at.asc())
            .first()
        )
        if found is not None:
            return found
        legacy = (
            agents.filter(Agent.machine_id == machine_id, Agent.hardware_id.is_(None))
            .order_by(Agent.enrolled_at.asc())
            .first()
        )
        if legacy is not None:
            legacy.hardware_id = hardware_id  # adoption
            return legacy
        return None

    candidates = [machine_id]
    if hostname:
        candidates.append(f"{machine_id}#{hostname}")
    return (
        agents.filter(Agent.machine_id.in_(candidates), Agent.hardware_id.is_(None))
        .order_by(Agent.enrolled_at.asc())
        .first()
    )


# --------------------------------------------------------------------------
# 2.1 POST /enroll
# --------------------------------------------------------------------------
@bp.post("/enroll")
def enroll():
    """Enrôlement d'un poste : idempotent sur (``machine_id``, ``hardware_id``).

    Rotation du jeton quand le poste est déjà connu. Deux postes clonés qui
    partagent le même ``machine_id`` obtiennent des enregistrements DISTINCTS
    (cf. ``_find_agent_for_enroll``).
    """
    ip = request.remote_addr or "unknown"
    if _enroll_rate_limited(ip):
        return jsonify({"error": "trop de tentatives d'enrôlement"}), 429

    data = _json_body()
    enrollment_token = data.get("enrollment_token")
    machine_id = data.get("machine_id")

    expected = current_app.config["ENROLLMENT_TOKEN"]
    if not enrollment_token or enrollment_token != expected:
        return jsonify({"error": "token d'enrôlement invalide"}), 401

    if not machine_id or not isinstance(machine_id, str):
        return jsonify({"error": "machine_id requis"}), 400

    hostname = data.get("hostname")
    os_version = data.get("os_version")
    agent_version = data.get("agent_version")
    raw_hardware = data.get("hardware_id")
    hardware_id = raw_hardware.strip() if isinstance(raw_hardware, str) else None
    hardware_id = hardware_id or None

    # Génère un nouveau token à chaque enrôlement (rotation).
    token = generate_agent_token()
    token_h = hash_token(token)

    agent = _find_agent_for_enroll(machine_id, hardware_id, hostname)
    if agent is None:
        stored_machine_id = machine_id
        if db.session.query(Agent.id).filter(
            Agent.machine_id == machine_id
        ).first() is not None:
            # Le MachineGuid est déjà pris par une AUTRE machine physique (image
            # clonée). La colonne étant UNIQUE, on stocke un identifiant dérivé.
            # Discriminant : l'empreinte matérielle si on l'a — sinon le nom
            # d'hôte, qui reste stable (à défaut, chaque enrôlement créerait un
            # nouvel enregistrement et le parc gonflerait sans fin).
            suffix = hardware_id or hostname
            if not suffix:
                return jsonify({
                    "error": "machine_id déjà utilisé par un autre poste et "
                             "aucun élément distinctif fourni (hardware_id ou hostname)"
                }), 409
            stored_machine_id = f"{machine_id}#{suffix}"
            current_app.logger.warning(
                "Enrôlement : MachineGuid %s déjà utilisé par un autre matériel "
                "(image clonée sans sysprep) — enregistrement distinct créé (%s).",
                machine_id, "empreinte" if hardware_id else "nom d'hôte",
            )
        agent = Agent(
            machine_id=stored_machine_id,
            hardware_id=hardware_id,
            hostname=hostname,
            os_version=os_version,
            agent_version=agent_version,
            token_hash=token_h,
            is_active=True,
            tags=[],
        )
        db.session.add(agent)
    else:
        # Révocation effective (SPEC §5) : un agent désactivé NE se réactive PAS
        # tout seul en se réenrôlant. Seule une réactivation admin explicite le
        # remet en service. On refuse l'enrôlement d'un poste révoqué.
        if not agent.is_active:
            return jsonify({"error": "agent révoqué"}), 403
        # Réenrôlement légitime : rotation du token + MAJ des métadonnées.
        agent.hostname = hostname or agent.hostname
        agent.os_version = os_version or agent.os_version
        agent.agent_version = agent_version or agent.agent_version
        agent.token_hash = token_h
        if hardware_id:
            agent.hardware_id = hardware_id

    # Emplacement (installeur par site) : le poste indique son site via config.ini.
    # On l'affecte UNIQUEMENT s'il n'a pas déjà d'emplacement (ne pas écraser une
    # affectation manuelle de l'admin). Le site est créé s'il n'existe pas encore.
    _assign_enroll_site(agent, data.get("site"))

    db.session.commit()

    return jsonify({"agent_id": str(agent.id), "agent_token": token}), 200


def _assign_enroll_site(agent: Agent, raw_site) -> None:
    """Affecte l'agent à un emplacement nommé (find-or-create), si pertinent."""
    if not raw_site or not isinstance(raw_site, str):
        return
    name = raw_site.strip()[:60]
    if not name or agent.site_id is not None:
        return
    site = (
        db.session.query(Site)
        .filter(db.func.lower(Site.name) == name.lower())
        .one_or_none()
    )
    if site is None:
        site = Site(name=name)
        db.session.add(site)
        db.session.flush()
    agent.site_id = site.id


# --------------------------------------------------------------------------
# 2.2 POST /agents/{agent_id}/heartbeat
# --------------------------------------------------------------------------
@bp.post("/agents/<agent_id>/heartbeat")
@agent_required
def heartbeat(agent_id):
    """Ping + insertion d'un point de métriques. Renvoie les commandes en attente + la config."""
    agent: Agent = g.agent
    data = _json_body()
    metrics = data.get("metrics") or {}

    agent.last_seen_at = utcnow()

    # Rafraîchit les métadonnées si l'agent les envoie (sans ré-enrôlement) :
    # corrige p.ex. un libellé d'OS obsolète ou une montée de version d'agent.
    if isinstance(data.get("os_version"), str) and data["os_version"]:
        agent.os_version = data["os_version"]
    if isinstance(data.get("agent_version"), str) and data["agent_version"]:
        agent.agent_version = data["agent_version"]
    if isinstance(data.get("hostname"), str) and data["hostname"]:
        agent.hostname = data["hostname"]
    # IP locales (IPv4) : absent = colonne inchangée.
    ips = _clean_local_ipv4(data.get("local_ipv4"))
    if ips is not None:
        agent.local_ipv4 = ips

    metric = Metric(
        agent_id=agent.id,
        ts=utcnow(),
        cpu_pct=_to_decimal_str(metrics.get("cpu_pct")),
        ram_used_pct=_to_decimal_str(metrics.get("ram_used_pct")),
        disk_free=metrics.get("disk_free") or {},
        uptime_seconds=_safe_int(metrics.get("uptime_seconds")),
        logged_in_user=metrics.get("logged_in_user"),
    )
    db.session.add(metric)

    # État des services Windows (supervision) — envoyé périodiquement par l'agent.
    # Upsert 1 ligne/agent (overwrite), comme AgentSecurity. Absent = on ne touche pas.
    services = data.get("services")
    if isinstance(services, list):
        svc = db.session.get(AgentServices, agent.id)
        if svc is None:
            svc = AgentServices(agent_id=agent.id)
            db.session.add(svc)
        svc.services = services
        svc.collected_at = utcnow()

    db.session.commit()

    pending_count = (
        db.session.query(Command)
        .filter(Command.agent_id == agent.id, Command.status == "pending")
        .count()
    )

    config = {
        "heartbeat_interval": current_app.config.get("AGENT_HEARTBEAT_INTERVAL", 30),
        "command_poll_interval": current_app.config.get("AGENT_COMMAND_POLL_INTERVAL", 8),
    }
    # Signalisation bureau à distance : présent si une session est en attente.
    remote_session = _remote_session_for_agent(agent, "/ws/remote/agent")
    # Signalisation auto-update : présent si une release plus récente est publiée.
    agent_update = _agent_update_for(agent)
    body = {
        "ok": True,
        "pending_commands": pending_count,
        "config": config,
        "remote_session": remote_session,
        "agent_update": agent_update,
    }
    # Tâches de lecture de pointeuse : clé présente seulement si non vide.
    # Isolé : une panne du planificateur ne doit jamais casser le battement.
    # Les tâches sont remises même si une mise à jour est annoncée (décision R12) :
    # seul le premier candidat peut réserver, donc retenir les tâches d'un PC qui ne
    # parvient pas à se mettre à jour bloquerait la pointeuse pour tous. Une tâche
    # perdue pendant la bascule expire (« sans compte rendu ») et le suivant la prend.
    pointeuse_jobs = []
    try:
        pointeuse_jobs = jobs_for_agent(agent, utcnow())
    except Exception:  # noqa: BLE001
        db.session.rollback()
        current_app.logger.exception("pointeuses : remise des tâches impossible")
        pointeuse_jobs = []
    if pointeuse_jobs:
        body["pointeuse_jobs"] = pointeuse_jobs
    return jsonify(body), 200


def _agent_has_live_session(agent: Agent) -> bool:
    """True si une session distante est en cours (ou en cours d'appariement).

    Sert à DIFFÉRER l'auto-update. Le script de bascule de l'agent fait
    ``taskkill /F /T /IM truesight-agent.exe`` : il tue le service **et** le
    helper/compagnon qui porte la session en cours. La prise en main est alors
    coupée net, côté agent, sans aucune trace côté serveur — exactement le
    symptôme « parfois le bureau à distance coupe tout seul ».

    Bornée par ``LIVE_SESSION_MAX_SECONDS`` : une ligne « active » restée
    bloquée ne doit pas geler les mises à jour de ce poste indéfiniment.
    """
    horizon = utcnow() - timedelta(seconds=LIVE_SESSION_MAX_SECONDS)
    return (
        db.session.query(RemoteSession.id)
        .filter(
            RemoteSession.agent_id == agent.id,
            RemoteSession.status.in_(("requested", "active")),
            RemoteSession.requested_at >= horizon,
        )
        .first()
        is not None
    )


def _agent_update_for(agent: Agent) -> dict | None:
    """Renvoie le manifeste de mise à jour pour un agent, ou None.

    Présent uniquement si l'auto-update est activé, qu'AUCUNE prise en main
    n'est en cours sur ce poste, ET qu'une release courante, strictement plus
    récente que la version rapportée par l'agent, existe avec son fichier
    disponible sur le disque. L'agent télécharge ensuite ``url``
    (endpoint ``/agents/<id>/package``, même Bearer).
    """
    if not current_app.config.get("AGENT_AUTO_UPDATE_ENABLED", True):
        return None
    # Une prise en main en cours passe AVANT la mise à jour : la bascule tuerait
    # la session (cf. _agent_has_live_session). On ré-annoncera au battement
    # suivant, session terminée.
    if _agent_has_live_session(agent):
        return None
    from .releases import current_release_available, version_gt

    rel = current_release_available()
    if rel is None or not version_gt(rel.version, agent.agent_version):
        return None
    base = request.host_url.rstrip("/")
    return {
        "version": rel.version,
        "url": f"{base}/api/v1/agents/{agent.id}/package",
        "sha256": rel.sha256,
        "size": rel.size,
    }


def _clean_local_ipv4(raw):
    """Adresses IPv4 valides (forme normalisée, 16 au plus) ; None si la clé est absente
    ou n'est pas une liste. Les chaînes invalides ou IPv6 sont ignorées en silence, ainsi
    que 0.0.0.0 et les réseaux plus larges qu'un /8 : ils feraient d'un PC le candidat de
    pointeuses qui ne sont pas sur son réseau."""
    if not isinstance(raw, list):
        return None
    out = []
    for item in raw:
        if not isinstance(item, str):
            continue
        try:
            iface = ipaddress.ip_interface(item.strip())
        except ValueError:
            continue
        if iface.version != 4 or iface.ip.is_unspecified or iface.network.prefixlen < 8:
            continue
        out.append(str(iface))
        if len(out) >= 16:
            break
    return out


def _safe_int(value):
    """Convertit en entier de façon tolérante (ou None)."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# 2.3 POST /agents/{agent_id}/inventory
# --------------------------------------------------------------------------
@bp.post("/agents/<agent_id>/inventory")
@agent_required
def inventory(agent_id):
    """Upsert de l'inventaire matériel + remplacement complet de l'inventaire logiciel."""
    agent: Agent = g.agent
    data = _json_body()
    hardware = data.get("hardware") or {}
    software = data.get("software") or []
    security = data.get("security")

    now = utcnow()

    # --- Upsert matériel (1 ligne par agent) ---
    hw = db.session.get(HardwareInventory, agent.id)
    if hw is None:
        hw = HardwareInventory(agent_id=agent.id)
        db.session.add(hw)
    hw.manufacturer = hardware.get("manufacturer")
    hw.model = hardware.get("model")
    hw.serial_number = hardware.get("serial_number")
    hw.cpu_model = hardware.get("cpu_model")
    hw.cpu_cores = _safe_int(hardware.get("cpu_cores"))
    hw.ram_total_mb = _safe_int(hardware.get("ram_total_mb"))
    hw.disks = hardware.get("disks") or []
    hw.mac_addresses = hardware.get("mac_addresses") or []
    hw.collected_at = now

    # --- Remplacement complet du logiciel pour cet agent ---
    db.session.query(SoftwareInventory).filter_by(agent_id=agent.id).delete(
        synchronize_session=False
    )
    if isinstance(software, list):
        for item in software:
            if not isinstance(item, dict):
                continue
            db.session.add(
                SoftwareInventory(
                    agent_id=agent.id,
                    name=item.get("name"),
                    version=item.get("version"),
                    publisher=item.get("publisher"),
                    install_date=_parse_install_date(item.get("install_date")),
                    collected_at=now,
                )
            )

    # --- Upsert sécurité (Defender + MAJ Windows), si fourni ---
    if isinstance(security, dict):
        sec = db.session.get(AgentSecurity, agent.id)
        if sec is None:
            sec = AgentSecurity(agent_id=agent.id)
            db.session.add(sec)
        sec.defender = security.get("defender") or {}
        sec.windows_update = security.get("windows_update") or {}
        sec.collected_at = now

    db.session.commit()
    return jsonify({"ok": True}), 200


# --------------------------------------------------------------------------
# 2.4 GET /agents/{agent_id}/commands
# --------------------------------------------------------------------------
def _collect_agent_work(agent: Agent) -> tuple[list, dict | None]:
    """Commandes ``pending`` (passées à ``dispatched``) + session distante en attente."""
    now = utcnow()
    pending = (
        db.session.query(Command)
        .filter(Command.agent_id == agent.id, Command.status == "pending")
        .order_by(Command.created_at.asc())
        .all()
    )

    out = []
    for cmd in pending:
        cmd.status = "dispatched"
        cmd.dispatched_at = now
        out.append(
            {
                "id": str(cmd.id),
                "shell": cmd.shell,
                "command_text": cmd.command_text,
                "timeout_seconds": cmd.timeout_seconds,
                # Contexte d'exécution : les agents anciens ignorent ce champ et
                # gardent leur comportement (SYSTEM), ce qui est le défaut.
                "run_as": cmd.run_as or "system",
            }
        )

    db.session.commit()

    # Signalisation bureau à distance : présent si une session est en attente.
    remote_session = _remote_session_for_agent(agent, "/ws/remote/agent")
    return out, remote_session


def _requested_wait_seconds() -> float:
    """Durée d'attente demandée par l'agent (``?wait=``), bornée par la config.

    Absent / invalide / ``0`` → 0 : réponse immédiate, c'est-à-dire **exactement**
    le comportement historique (les agents antérieurs ne sont pas affectés).
    """
    cap = float(current_app.config.get("COMMANDS_LONGPOLL_MAX_SECONDS", 25) or 0)
    if cap <= 0:
        return 0.0  # coupe-circuit d'exploitation
    raw = request.args.get("wait")
    if not raw:
        return 0.0
    try:
        asked = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(asked, cap))


@bp.get("/agents/<agent_id>/commands")
@agent_required
def get_commands(agent_id):
    """Récupère les commandes ``pending`` de l'agent et les passe à ``dispatched``.

    Avec ``?wait=<secondes>`` (long-polling) : si rien n'est à faire, la requête
    est maintenue ouverte jusqu'à ``wait`` secondes et **relâchée dès** qu'une
    commande ou une demande de bureau à distance apparaît (cf. ``wake.py``) →
    prise en main quasi immédiate au lieu d'attendre le sondage suivant.
    """
    agent: Agent = g.agent
    aid = agent.id
    wait_seconds = _requested_wait_seconds()

    # ARMER AVANT DE LIRE : sinon une commande créée entre la lecture et la mise
    # en attente positionnerait l'événement… que l'on viendrait d'effacer.
    event = wake.arm(aid) if wait_seconds > 0 else None

    out, remote_session = _collect_agent_work(agent)

    if event is not None and not out and not remote_session:
        # Rien à faire : on RELÂCHE la connexion base avant de dormir, sinon
        # chaque agent en attente immobiliserait une connexion du pool.
        db.session.remove()
        if wake.wait(event, wait_seconds):
            # Réveillé : l'agent a rejoint la session ; on relit une seule fois.
            agent = db.session.get(Agent, aid)
            if agent is None:  # supprimé pendant l'attente : cas limite
                return jsonify({"commands": [], "remote_session": None}), 200
            out, remote_session = _collect_agent_work(agent)

    return jsonify({"commands": out, "remote_session": remote_session}), 200


# --------------------------------------------------------------------------
# 2.5 POST /commands/{command_id}/result
# --------------------------------------------------------------------------
@bp.post("/commands/<command_id>/result")
@agent_required_by_command
def post_result(command_id):
    """Réception du résultat d'exécution d'une commande (upsert + maj statut).

    L'authentification (décorateur ``agent_required_by_command``) garantit déjà
    que le Bearer token correspond à l'agent propriétaire de la commande et
    expose celle-ci via ``g.command``.

    Résultat TARDIF : accepté, même si la commande a déjà été déclarée perdue
    (``timeout`` posé par ``command_expiry``). Il remplace alors le résultat
    synthétique — la perte n'était qu'une présomption, la vraie sortie fait foi.
    """
    cmd: Command = g.command
    cmd_uuid = cmd.id

    data = _json_body()
    exit_code = _safe_int(data.get("exit_code"))
    stdout = data.get("stdout") or ""
    stderr = data.get("stderr") or ""
    duration = _to_decimal_str(data.get("duration_seconds"))

    # Troncature à 1 Mo (cf. SPEC §2.5).
    max_bytes = current_app.config.get("COMMAND_OUTPUT_MAX_BYTES", 1024 * 1024)
    stdout = _truncate(stdout, max_bytes)
    stderr = _truncate(stderr, max_bytes)

    now = utcnow()
    result = db.session.get(CommandResult, cmd_uuid)
    if result is None:
        result = CommandResult(command_id=cmd_uuid)
        db.session.add(result)
    result.exit_code = exit_code
    result.stdout = stdout
    result.stderr = stderr
    result.duration_seconds = duration
    result.received_at = now

    # Statut final.
    if str(data.get("status", "")).lower() == "timeout":
        cmd.status = "timeout"
    elif exit_code is None or exit_code != 0:
        cmd.status = "error"
    else:
        cmd.status = "done"
    cmd.completed_at = now

    # Purge des secrets : pour une commande marquée sensible (création de compte
    # avec mot de passe), on efface le command_text une fois exécutée — il n'est
    # plus nécessaire et ne doit pas persister en base.
    if getattr(cmd, "redact_after_run", False):
        cmd.command_text = "[secret purgé après exécution]"

    db.session.commit()
    return jsonify({"ok": True}), 200


# --------------------------------------------------------------------------
# POST /agents/{agent_id}/pointeuse-jobs/{job_id} : compte rendu d'une lecture
# --------------------------------------------------------------------------
@bp.post("/agents/<agent_id>/pointeuse-jobs/<job_id>")
@agent_required
def pointeuse_report(agent_id, job_id):
    """Compte rendu d'une tâche de pointeuse (spec § 6.4).

    400 : corps qui n'est pas un objet JSON ; 404 : tâche inconnue ; 409 : tâche
    d'un autre PC ou déjà close. Dans ces trois cas, rien n'est modifié.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "corps JSON (objet) attendu"}), 400
    try:
        job_uuid = uuid.UUID(str(job_id))
    except ValueError:
        return jsonify({"error": "tâche introuvable"}), 404
    payload, code = handle_report(g.agent, job_uuid, data, utcnow())
    return jsonify(payload), code


def _truncate(text: str, max_bytes: int) -> str:
    """Tronque une chaîne à ``max_bytes`` octets UTF-8 sans casser un caractère."""
    if text is None:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return truncated + "\n[...sortie tronquée à 1 Mo...]"
