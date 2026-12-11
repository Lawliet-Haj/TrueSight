"""Migrations de schéma idempotentes (PostgreSQL).

``db.create_all()`` crée les tables manquantes mais n'ajoute JAMAIS de colonne à
une table existante. Pour les nouvelles colonnes sur ``agents`` (display_name,
site_id) on exécute donc des ``ALTER TABLE ... ADD COLUMN IF NOT EXISTS`` au
démarrage — sans effet sur une base neuve, et sans SQL manuel sur le VPS.

Sous SQLite (tests), ``create_all`` crée déjà ``agents`` avec ces colonnes : on
ne fait rien.
"""
import logging

from sqlalchemy import text

from .extensions import db

_logger = logging.getLogger("truesight.migrations")


def ensure_schema():
    """Ajoute les colonnes/contraintes récentes sur une base PostgreSQL existante."""
    bind = db.session.get_bind()
    if bind.dialect.name != "postgresql":
        return  # SQLite (tests) : create_all a déjà le schéma à jour.

    statements = [
        "ALTER TABLE agents ADD COLUMN IF NOT EXISTS display_name text",
        # Empreinte matérielle : distingue deux postes clonés au même MachineGuid.
        "ALTER TABLE agents ADD COLUMN IF NOT EXISTS hardware_id text",
        "CREATE INDEX IF NOT EXISTS ix_agents_hardware_id ON agents (hardware_id)",
        "ALTER TABLE agents ADD COLUMN IF NOT EXISTS site_id uuid",
        # Emplacement pré-affecté sur un lien d'installation (si la table existait
        # déjà d'un déploiement antérieur sans cette colonne).
        "ALTER TABLE install_tokens ADD COLUMN IF NOT EXISTS site_id uuid",
        # Purge du command_text après exécution (commandes sensibles).
        "ALTER TABLE commands ADD COLUMN IF NOT EXISTS redact_after_run boolean NOT NULL DEFAULT false",
        # Contexte d'exécution d'une commande ('system' ou 'user').
        "ALTER TABLE commands ADD COLUMN IF NOT EXISTS run_as text NOT NULL DEFAULT 'system'",
        # Lot d'exécution : regroupe les commandes d'un même envoi groupé.
        "ALTER TABLE commands ADD COLUMN IF NOT EXISTS batch_id uuid",
        "CREATE INDEX IF NOT EXISTS ix_commands_batch_id ON commands (batch_id)",
        # Préférences UI par utilisateur (ordre des onglets de la fiche poste…).
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS preferences jsonb",
        # Invitation d'un compte : nom de la personne + jeton à usage unique
        # (empreinte seule) pour qu'elle choisisse son mot de passe.
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS name text",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS invite_token_hash text",
        "CREATE INDEX IF NOT EXISTS ix_users_invite_token_hash ON users (invite_token_hash)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS invite_expires_at timestamptz",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS invited_at timestamptz",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS password_changed_at timestamptz",
        # Codes de secours de la double authentification (empreintes seules).
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_recovery_codes jsonb",
        # Jeton d'installation en clair (re-affichage de la commande d'un lien actif).
        "ALTER TABLE install_tokens ADD COLUMN IF NOT EXISTS token_plain text",
        # Contexte d'alerte (ex. service_down : quels services). Tables nouvelles
        # (agent_services, service_watches, remediation_attempts) créées par create_all.
        "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS context jsonb",
        # Adresses IPv4 locales du poste (choix d'un PC pour une pointeuse).
        "ALTER TABLE agents ADD COLUMN IF NOT EXISTS local_ipv4 jsonb",
    ]
    for stmt in statements:
        try:
            db.session.execute(text(stmt))
            db.session.commit()
        except Exception as exc:  # noqa: BLE001 - migration tolérante.
            db.session.rollback()
            _logger.warning("Migration ignorée (%s) : %s", stmt, exc)

    # Contrainte de clé étrangère (pas d'IF NOT EXISTS pour une contrainte :
    # on tente, on ignore si elle existe déjà).
    try:
        db.session.execute(text(
            "ALTER TABLE agents ADD CONSTRAINT fk_agents_site "
            "FOREIGN KEY (site_id) REFERENCES sites(id) ON DELETE SET NULL"
        ))
        db.session.commit()
    except Exception:  # noqa: BLE001 - contrainte déjà présente.
        db.session.rollback()

    # Index sur site_id (accélère le filtrage par emplacement).
    try:
        db.session.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_agents_site_id ON agents (site_id)"
        ))
        db.session.commit()
    except Exception:  # noqa: BLE001
        db.session.rollback()
