"""Modèles de données TrueSight (cf. SPEC §1).

Les noms de tables et de colonnes sont NORMATIFS — ils correspondent exactement
au schéma du SPEC. Les UUID sont générés côté Python (default=uuid4).

Portabilité : on utilise les types PostgreSQL natifs (JSONB, ARRAY(text), INET,
numeric, timestamptz) via ``sqlalchemy.dialects.postgresql``, avec une variante
``.with_variant(...)`` pour SQLite afin de permettre les tests en base mémoire.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    Uuid,
)
from sqlalchemy.dialects.postgresql import ARRAY, INET, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from .extensions import db


def utcnow() -> datetime:
    """Horodatage UTC « aware » (timezone explicite)."""
    return datetime.now(timezone.utc)


# Types portables : PostgreSQL natif + repli SQLite pour les tests.
JSONType = JSONB().with_variant(JSON(), "sqlite")
TextArrayType = ARRAY(Text).with_variant(JSON(), "sqlite")
InetType = INET().with_variant(String(64), "sqlite")
TZDateTime = DateTime(timezone=True)

# Clé primaire bigint auto-incrémentée : BIGINT sous PostgreSQL (équivaut à
# BIGSERIAL via autoincrement), mais INTEGER sous SQLite car SQLite n'auto-
# incrémente que les colonnes « INTEGER PRIMARY KEY ». Le comportement métier
# est identique ; seuls les tests utilisent SQLite.
BigIntPK = BigInteger().with_variant(Integer(), "sqlite")


class Site(db.Model):
    """Emplacement / site regroupant des postes (table ``sites``).

    Équivalent des « Organisations » d'un RMM : Madagascar, Tunisie, Direction…
    Un agent appartient à au plus un site (``agent.site_id``).
    """

    __tablename__ = "sites"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    color: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)


class Agent(db.Model):
    """Poste enrôlé dans le parc (table ``agents``)."""

    __tablename__ = "agents"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    machine_id: Mapped[str] = mapped_column(Text, unique=True, nullable=False, index=True)
    # Empreinte du MATÉRIEL (UUID SMBIOS / série BIOS), envoyée par l'agent.
    # Le ``machine_id`` ci-dessus vient du MachineGuid du registre, qui est
    # DUPLIQUÉ par un clonage d'image sans sysprep : deux postes physiques
    # distincts réclamaient alors le même enregistrement et se volaient le jeton
    # à chaque réenrôlement. Cette empreinte lève l'ambiguïté (cf. api_agent).
    # Nulle pour les postes enrôlés avant son introduction : ils l'adoptent au
    # premier réenrôlement.
    hardware_id: Mapped[str | None] = mapped_column(Text, index=True)
    hostname: Mapped[str | None] = mapped_column(Text)
    # Nom convivial donné par l'admin (sinon on affiche le hostname).
    display_name: Mapped[str | None] = mapped_column(Text)
    agent_version: Mapped[str | None] = mapped_column(Text)
    os_version: Mapped[str | None] = mapped_column(Text)
    enrolled_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    token_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    tags: Mapped[list] = mapped_column(TextArrayType, default=list)
    # Emplacement (site) du poste — null = non assigné.
    site_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("sites.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Adresses IPv4 locales du poste (« a.b.c.d/nn »), pour choisir un PC du bon
    # réseau pour une pointeuse.
    local_ipv4: Mapped[list | None] = mapped_column(JSONType)

    # Relations (suppression en cascade côté ORM + côté SGBD).
    hardware = relationship(
        "HardwareInventory", back_populates="agent",
        uselist=False, cascade="all, delete-orphan", passive_deletes=True,
    )
    software = relationship(
        "SoftwareInventory", back_populates="agent",
        cascade="all, delete-orphan", passive_deletes=True,
    )
    metrics = relationship(
        "Metric", back_populates="agent",
        cascade="all, delete-orphan", passive_deletes=True,
    )
    commands = relationship(
        "Command", back_populates="agent",
        cascade="all, delete-orphan", passive_deletes=True,
    )


class HardwareInventory(db.Model):
    """Inventaire matériel courant (1 ligne par agent — table ``hardware_inventory``)."""

    __tablename__ = "hardware_inventory"

    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True
    )
    manufacturer: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    serial_number: Mapped[str | None] = mapped_column(Text)
    cpu_model: Mapped[str | None] = mapped_column(Text)
    cpu_cores: Mapped[int | None] = mapped_column(Integer)
    ram_total_mb: Mapped[int | None] = mapped_column(Integer)
    disks: Mapped[list | None] = mapped_column(JSONType)
    mac_addresses: Mapped[list | None] = mapped_column(JSONType)
    collected_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)

    agent = relationship("Agent", back_populates="hardware")


class SoftwareInventory(db.Model):
    """Logiciel installé (remplacé en bloc par agent — table ``software_inventory``)."""

    __tablename__ = "software_inventory"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str | None] = mapped_column(Text)
    version: Mapped[str | None] = mapped_column(Text)
    publisher: Mapped[str | None] = mapped_column(Text)
    install_date: Mapped[Date | None] = mapped_column(Date)
    collected_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)

    agent = relationship("Agent", back_populates="software")


class AgentSecurity(db.Model):
    """État de sécurité d'un poste (1 ligne par agent — table ``agent_security``).

    Collecté avec l'inventaire (~12 h) : antivirus Defender + MAJ Windows en
    attente. Stocké en JSON pour rester souple (structure susceptible d'évoluer).
    """

    __tablename__ = "agent_security"

    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True
    )
    defender: Mapped[dict | None] = mapped_column(JSONType)
    windows_update: Mapped[dict | None] = mapped_column(JSONType)
    collected_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)


class Metric(db.Model):
    """Point de télémétrie (série temporelle — table ``metrics``)."""

    __tablename__ = "metrics"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    ts: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow, index=True)
    cpu_pct: Mapped[float | None] = mapped_column(Numeric(5, 2))
    ram_used_pct: Mapped[float | None] = mapped_column(Numeric(5, 2))
    disk_free: Mapped[dict | None] = mapped_column(JSONType)
    uptime_seconds: Mapped[int | None] = mapped_column(BigInteger)
    logged_in_user: Mapped[str | None] = mapped_column(Text)

    agent = relationship("Agent", back_populates="metrics")

    __table_args__ = (
        db.Index("ix_metrics_agent_ts", "agent_id", ts.desc()),
    )


class User(db.Model):
    """Compte d'accès au dashboard (table ``users``)."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(Text, unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, default="viewer", nullable=False)
    mfa_secret: Mapped[str | None] = mapped_column(Text)
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Codes de secours de la double authentification (cf. mfa_recovery) : liste
    # d'EMPREINTES SHA-256, jamais les codes. Un code utilisé est retiré. NULL
    # pour un compte activé avant leur introduction : zéro code.
    mfa_recovery_codes: Mapped[list | None] = mapped_column(JSONType)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Préférences UI par utilisateur (JSON souple). Ex. {"tab_order": [...]} pour
    # l'ordre des onglets de la fiche poste. Peut être NULL sur d'anciennes lignes.
    preferences: Mapped[dict | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    # Nom de la personne : sert à l'e-mail d'invitation et à la traçabilité —
    # « qui est ce compte » se lit mal dans une adresse seule.
    name: Mapped[str | None] = mapped_column(Text)
    # INVITATION : un jeton à usage unique permet à la personne de choisir
    # elle-même son mot de passe. Seule l'EMPREINTE est stockée — une copie de
    # la base ne permet donc pas de reconstituer les liens encore valides.
    invite_token_hash: Mapped[str | None] = mapped_column(Text, index=True)
    invite_expires_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    invited_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    # Horodatage du dernier changement de mot de passe : toute session ouverte
    # AVANT cette date est refusée (une réinitialisation doit fermer les
    # sessions en cours, sinon le compte compromis reste ouvert).
    password_changed_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class Command(db.Model):
    """Commande à distance mise en file (table ``commands``)."""

    __tablename__ = "commands"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id"), nullable=True
    )
    shell: Mapped[str] = mapped_column(Text, nullable=False)
    command_text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, default="pending", nullable=False, index=True)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=120, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    dispatched_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    completed_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    # Purge du ``command_text`` une fois la commande exécutée (commandes sensibles :
    # création de compte avec mot de passe). Posé par l'endpoint, appliqué dans post_result.
    redact_after_run: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Contexte d'exécution : 'system' (le service, session 0) ou 'user' (la
    # session de la personne connectée). Certaines actions n'ont AUCUN effet
    # depuis la session 0 — verrouiller l'écran, afficher une fenêtre : elles
    # s'appliqueraient au bureau invisible de la session 0.
    run_as: Mapped[str] = mapped_column(Text, default="system", nullable=False)
    # LOT d'exécution : même valeur pour toutes les commandes issues d'un envoi
    # groupé. Sans lui, lancer un script sur 20 postes produisait 20 commandes
    # sans lien entre elles — il fallait ouvrir 20 fiches pour lire les retours.
    # NULL pour une commande unitaire.
    batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)

    agent = relationship("Agent", back_populates="commands")
    result = relationship(
        "CommandResult", back_populates="command",
        uselist=False, cascade="all, delete-orphan", passive_deletes=True,
    )


class CommandResult(db.Model):
    """Résultat d'exécution d'une commande (table ``command_results``)."""

    __tablename__ = "command_results"

    command_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("commands.id", ondelete="CASCADE"), primary_key=True
    )
    exit_code: Mapped[int | None] = mapped_column(Integer)
    stdout: Mapped[str | None] = mapped_column(Text)
    stderr: Mapped[str | None] = mapped_column(Text)
    duration_seconds: Mapped[float | None] = mapped_column(Numeric(8, 2))
    received_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)

    command = relationship("Command", back_populates="result")


class PatchJob(db.Model):
    """Campagne d'installation de correctifs Windows (table ``patch_jobs``).

    Relie une demande d'installation (par poste ou groupée) à la commande émise
    dans le pipeline existant (``commands``). Le **statut est dérivé à la lecture**
    depuis la commande liée et son résultat (``CommandResult.exit_code == 3010``
    = redémarrage requis) — pas de colonne d'état à maintenir. Conserve
    l'historique (mode, KB ciblés, auteur, date) pour la fiche poste et l'audit.
    """

    __tablename__ = "patch_jobs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Lien vers la commande matérialisée. SET NULL : si la commande est purgée,
    # l'historique de la campagne reste (sans pouvoir relire son résultat).
    command_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("commands.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id"), nullable=True
    )
    # Mode demandé : 'all' | 'critical' | 'selected'.
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    # KB ciblés (uniquement renseigné pour le mode 'selected').
    kb_list: Mapped[list | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow, index=True)


class AuditLog(db.Model):
    """Journal d'audit append-only (table ``audit_log``)."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow, index=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target_agent: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    ip: Mapped[str | None] = mapped_column(InetType)
    details: Mapped[dict | None] = mapped_column(JSONType)


class AlertRule(db.Model):
    """Règle d'alerte configurable (table ``alert_rules``)."""

    __tablename__ = "alert_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    threshold: Mapped[float] = mapped_column(Numeric)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class Alert(db.Model):
    """Alerte déclenchée (table ``alerts``)."""

    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rule_id: Mapped[int] = mapped_column(Integer, ForeignKey("alert_rules.id"), nullable=False)
    triggered_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    notified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Contexte additionnel (ex. service_down : quels services sont tombés). NULL
    # pour les règles historiques (offline/cpu/ram/disk). Rétro-compatible.
    context: Mapped[dict | None] = mapped_column(JSONType)


class AgentServices(db.Model):
    """État des services Windows d'un poste (1 ligne par agent — ``agent_services``).

    Rafraîchi au heartbeat (détection rapide). ``services`` = liste compacte
    ``[{name, display_name, state, start_mode}]``. Calqué sur ``AgentSecurity``.
    """

    __tablename__ = "agent_services"

    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True
    )
    services: Mapped[list | None] = mapped_column(JSONType)
    collected_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)


class ServiceWatch(db.Model):
    """Service Windows attendu et sa politique de remédiation (``service_watches``).

    Définit quels services DOIVENT tourner, sur quel périmètre, et si l'agent doit
    les redémarrer automatiquement (opt-in) quand ils tombent.
    """

    __tablename__ = "service_watches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    service_name: Mapped[str] = mapped_column(Text, nullable=False)
    # Périmètre : 'global' (tous), 'site' (scope_value = site_id), 'tag' (scope_value = tag).
    scope: Mapped[str] = mapped_column(Text, default="global", nullable=False)
    scope_value: Mapped[str | None] = mapped_column(Text)
    auto_restart: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)


class RemediationAttempt(db.Model):
    """Tentative de remédiation automatique (``remediation_attempts``).

    Sert aux garde-fous anti-boucle (cooldown / max tentatives) et à l'historique.
    Le statut est dérivé/mis à jour depuis le ``CommandResult`` lié.
    """

    __tablename__ = "remediation_attempts"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    service_name: Mapped[str] = mapped_column(Text, nullable=False)
    command_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("commands.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow, index=True)
    outcome: Mapped[str | None] = mapped_column(Text)


class AgentRelease(db.Model):
    """Paquet d'agent publié (table ``agent_releases``).

    Le binaire (dossier onedir PyInstaller zippé) est stocké sur le disque
    (volume ``AGENT_RELEASE_DIR``) ; cette table n'en conserve que les
    métadonnées. La release marquée ``is_current`` est celle servie pour
    l'auto-update (heartbeat) ET le lien d'installation.
    """

    __tablename__ = "agent_releases"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    is_current: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    published_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id"), nullable=True
    )
    published_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)


class InstallToken(db.Model):
    """Lien d'installation à usage différé (table ``install_tokens``).

    Un admin génère un jeton (stocké hashé) ; le poste cible l'échange contre le
    paquet de l'agent + un ``config.ini`` (URL serveur + enrollment_token). Le
    jeton est révocable et expirable ; le ``enrollment_token`` n'apparaît jamais
    dans l'URL copiée par l'admin (il n'est servi qu'au script d'installation
    via HTTPS, contre le jeton d'installation).
    """

    __tablename__ = "install_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    # Jeton EN CLAIR, conservé pour pouvoir ré-afficher la commande d'installation
    # d'un lien actif (le hash ne le permet pas). Effacé à la révocation ; jamais
    # exposé en masse (révélé à la demande via un endpoint audité). NULL pour les
    # liens créés avant cette fonctionnalité.
    token_plain: Mapped[str | None] = mapped_column(Text)
    label: Mapped[str | None] = mapped_column(Text)
    # Emplacement pré-affecté : les postes installés via ce lien rejoignent ce site.
    site_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("sites.id", ondelete="SET NULL"), nullable=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    use_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class RemoteSession(db.Model):
    """Session de bureau à distance (table ``remote_sessions``, cf. REMOTE.md §6).

    Un admin demande une session sur un agent : on crée une ligne ``requested``
    avec le hash SHA-256 du jeton de session (jamais le jeton en clair). Le relais
    WebSocket apparie 1 agent + 1 viewer puis passe la session à ``active`` ; à la
    déconnexion de l'un des deux, elle passe à ``ended``. Le jeton est à usage
    unique et à TTL court (~60 s pour s'apparier).
    """

    __tablename__ = "remote_sessions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id"), nullable=True
    )
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        Text, default="requested", nullable=False, index=True
    )
    # Nature de la session : 'remote' = bureau à distance (capture écran),
    # 'terminal' = terminal interactif (shell PTY). L'agent lit ``kind`` pour
    # décider entre capture vs terminal. Le relais WebSocket est identique dans
    # les deux cas (mêmes chemins /ws/remote/agent et /ws/remote/viewer).
    kind: Mapped[str] = mapped_column(Text, default="remote", nullable=False)
    # Shell utilisé quand ``kind == 'terminal'`` ('powershell' ou 'cmd').
    shell: Mapped[str | None] = mapped_column(Text)
    requested_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    ended_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class Pointeuse(db.Model):
    """Pointeuse ZKTeco lue par un PC du parc (table ``pointeuses``).

    Le jeton Odoo et la Comm Key sont chiffrés (``pointeuse_crypto``) ; aucun
    pointage ni nom de personne n'est stocké ici.
    """

    __tablename__ = "pointeuses"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    site_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("sites.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    ip: Mapped[str | None] = mapped_column(Text)
    port: Mapped[int] = mapped_column(Integer, default=4370, nullable=False)
    comm_key_enc: Mapped[str | None] = mapped_column(Text)
    odoo_url: Mapped[str | None] = mapped_column(Text)
    odoo_token_enc: Mapped[str | None] = mapped_column(Text)
    interval_min: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    set_clock: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    clock_threshold_s: Mapped[int] = mapped_column(Integer, default=60, nullable=False)
    alert_after_min: Mapped[int] = mapped_column(Integer, default=60, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    blocked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    blocked_message: Mapped[str | None] = mapped_column(Text)
    test_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # PC titulaire (celui qui lit d'habitude) et réservation en cours.
    holder_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="SET NULL"), nullable=True
    )
    lease_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="SET NULL"), nullable=True
    )
    lease_until: Mapped[datetime | None] = mapped_column(TZDateTime)
    lease_job_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    next_due_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    last_success_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    last_clock_offset_s: Mapped[int | None] = mapped_column(Integer)
    record_count: Mapped[int | None] = mapped_column(Integer)
    record_capacity: Mapped[int | None] = mapped_column(Integer)
    user_count: Mapped[int | None] = mapped_column(Integer)
    fingerprint: Mapped[str | None] = mapped_column(Text)
    serial: Mapped[str | None] = mapped_column(Text)
    device_name: Mapped[str | None] = mapped_column(Text)
    firmware: Mapped[str | None] = mapped_column(Text)
    failing_since: Mapped[datetime | None] = mapped_column(TZDateTime)
    last_failure_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    waiting_since: Mapped[datetime | None] = mapped_column(TZDateTime)
    alert_failure_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    alert_memory_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    alert_blocked_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)


class PointeusePc(db.Model):
    """État d'un PC vis-à-vis d'une pointeuse (table ``pointeuse_pc``)."""

    __tablename__ = "pointeuse_pc"

    pointeuse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("pointeuses.id", ondelete="CASCADE"), primary_key=True
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True
    )
    last_ok_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    last_fail_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    last_fail_kind: Mapped[str | None] = mapped_column(Text)
    consecutive_unreachable: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pause_until: Mapped[datetime | None] = mapped_column(TZDateTime)


class PointeuseTentative(db.Model):
    """Une tentative de lecture ou de test (table ``pointeuse_tentatives``).

    ``id`` est aussi le ``job_id`` remis au PC. Gardées 30 jours.
    """

    __tablename__ = "pointeuse_tentatives"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    pointeuse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("pointeuses.id", ondelete="CASCADE"), nullable=False, index=True
    )
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("agents.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[str] = mapped_column(Text, default="sync", nullable=False)  # sync|test
    # running | ok | error | no_report
    status: Mapped[str] = mapped_column(Text, default="running", nullable=False)
    error_kind: Mapped[str | None] = mapped_column(Text)
    message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    sent: Mapped[int | None] = mapped_column(Integer)
    created: Mapped[int | None] = mapped_column(Integer)
    already: Mapped[int | None] = mapped_column(Integer)
    anomalies: Mapped[int | None] = mapped_column(Integer)
    bad_clock: Mapped[int | None] = mapped_column(Integer)
    clock_offset_s: Mapped[int | None] = mapped_column(Integer)
    clock_set: Mapped[bool | None] = mapped_column(Boolean)
    full_resend: Mapped[bool | None] = mapped_column(Boolean)
    record_count: Mapped[int | None] = mapped_column(Integer)
    duration_s: Mapped[float | None] = mapped_column(Numeric)
