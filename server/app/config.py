"""Configuration du serveur TrueSight.

Toutes les valeurs sont lues depuis l'environnement (cf. SPEC §4.1).
Les variables marquées obligatoires lèvent une erreur si absentes en production ;
des valeurs de repli sûres sont fournies pour le développement et les tests.
"""
import os


def _get_bool(name: str, default: bool) -> bool:
    """Lit une variable d'environnement booléenne de façon tolérante."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "oui")


def _get_int(name: str, default: int) -> int:
    """Lit une variable d'environnement entière avec valeur de repli."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _get_float(name: str, default: float) -> float:
    """Lit une variable d'environnement flottante avec valeur de repli."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


class Config:
    """Configuration Flask de base, alimentée par l'environnement."""

    # --- Base de données -------------------------------------------------
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL",
        "postgresql+psycopg://truesight:truesight@db:5432/truesight",
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,  # évite les connexions mortes (VPS, longues inactivités)
        "pool_recycle": 1800,
        # Le long-polling fait vivre beaucoup de threads en parallèle. Ils rendent
        # leur connexion AVANT d'attendre (cf. api_agent.get_commands), donc le pool
        # reste petit ; on garde tout de même de la marge pour les rafales.
        "pool_size": 10,
        "max_overflow": 20,
    }

    # --- Veille externe ("homme mort") ------------------------------------
    # URL à appeler périodiquement pour dire "je vais bien" (healthchecks.io,
    # Better Stack, cron-monitor…). Le signal n'est émis QUE si le cycle de fond
    # a réussi, donc il prouve que l'application ET la base répondent.
    # Si TrueSight s'arrête — ou si tout le VPS tombe — les appels cessent et
    # c'est le service TIERS qui alerte. C'est le seul moyen d'être prévenu
    # quand le superviseur lui-même est mort : ses propres alertes ne partiraient
    # évidemment plus. Vide = désactivé.
    WATCHDOG_PING_URL = os.environ.get("WATCHDOG_PING_URL", "").strip()
    WATCHDOG_PING_INTERVAL_SECONDS = _get_int("WATCHDOG_PING_INTERVAL_SECONDS", 300)

    # --- Limite d'enrôlement (anti-bruteforce du jeton partagé) ----------
    # Un DÉPLOIEMENT DE MASSE fait enrôler des dizaines de postes en quelques
    # minutes, et tout un site sort souvent par une SEULE IP publique (NAT) : le
    # quota par IP est alors atteint et les postes reçoivent 429, donc ne
    # s'enrôlent pas. Ces valeurs sont volontairement configurables pour être
    # ouvertes le temps d'une campagne puis resserrées ensuite.
    ENROLL_RATE_MAX_ATTEMPTS = _get_int("ENROLL_RATE_MAX_ATTEMPTS", 20)
    ENROLL_RATE_WINDOW_SECONDS = _get_int("ENROLL_RATE_WINDOW_SECONDS", 60)

    # --- Long-polling des commandes -------------------------------------
    # Durée maximale pendant laquelle le serveur garde ouverte la requête de
    # sondage d'un agent quand il n'y a rien à faire. L'agent est relâché dès
    # qu'une commande ou une session distante apparaît (cf. wake.py) → prise en
    # main quasi instantanée au lieu d'attendre le prochain sondage.
    # **0 = désactivé** : coupe-circuit d'exploitation (réponse immédiate, comme
    # avant) sans avoir à redéployer les agents.
    COMMANDS_LONGPOLL_MAX_SECONDS = _get_int("COMMANDS_LONGPOLL_MAX_SECONDS", 25)

    # --- Sécurité / sessions --------------------------------------------
    # SECRET_KEY est obligatoire ; valeur de repli uniquement pour le dev/tests.
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-key-change-me")

    # Cookies de session sécurisés (cf. SPEC §5).
    SESSION_COOKIE_SECURE = _get_bool("SESSION_COOKIE_SECURE", True)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = _get_int("SESSION_LIFETIME_SECONDS", 3600)

    # --- En-têtes de sécurité HTTP --------------------------------------
    # HSTS n'est émis que sur une requête HTTPS (cf. _register_security_headers).
    ENABLE_HSTS = _get_bool("ENABLE_HSTS", True)
    # Content-Security-Policy STRICTE par défaut. Tous les assets sont auto-hébergés
    # (Chart.js, xterm, polices) et les scripts inline ont été externalisés, donc
    # script-src 'self' (aucun script externe ni inline). 'unsafe-inline' n'est gardé
    # que pour les STYLES (attributs style= omniprésents + styles injectés par xterm)
    # — risque faible. ws:/wss: pour le bureau à distance ; data:/blob: pour les
    # captures (canvas). Surchargeable via la variable d'environnement.
    _DEFAULT_CSP = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "font-src 'self'; "
        "connect-src 'self' ws: wss:; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    CONTENT_SECURITY_POLICY = os.environ.get("CONTENT_SECURITY_POLICY", _DEFAULT_CSP).strip()

    # --- Secrets métier --------------------------------------------------
    ENROLLMENT_TOKEN = os.environ.get("ENROLLMENT_TOKEN", "dev-enrollment-token")

    # --- Intégration n8n (alertes) --------------------------------------
    N8N_WEBHOOK_URL = os.environ.get("N8N_WEBHOOK_URL", "").strip()

    # --- Affichage IHM ---------------------------------------------------
    # Étiquette d'emplacement du relais affichée dans la barre du haut (cosmétique).
    # Vide => le bloc « relais … » est masqué (pas de donnée factice affichée).
    RELAY_REGION = os.environ.get("RELAY_REGION", "").strip()

    # --- Pilotage central de l'agent (renvoyé au heartbeat, cf. SPEC §2.2) ---
    # La présence n'a pas besoin d'être instantanée : 30 s suffit (décision projet).
    AGENT_HEARTBEAT_INTERVAL = _get_int("AGENT_HEARTBEAT_INTERVAL", 30)
    AGENT_COMMAND_POLL_INTERVAL = _get_int("AGENT_COMMAND_POLL_INTERVAL", 8)

    # --- Réseau : confiance au reverse-proxy (nginx) --------------------
    # True en production (derrière nginx). Mettre à false pour un accès direct (dev).
    TRUST_PROXY = _get_bool("TRUST_PROXY", True)

    # --- Seuils & rétention ---------------------------------------------
    OFFLINE_THRESHOLD_SECONDS = _get_int("OFFLINE_THRESHOLD_SECONDS", 300)
    METRICS_RETENTION_DAYS = _get_int("METRICS_RETENTION_DAYS", 90)
    ALERT_DISK_LOW_PCT = _get_float("ALERT_DISK_LOW_PCT", 10.0)
    ALERT_CPU_HIGH_PCT = _get_float("ALERT_CPU_HIGH_PCT", 90.0)
    ALERT_RAM_HIGH_PCT = _get_float("ALERT_RAM_HIGH_PCT", 90.0)

    # --- Supervision des services & auto-remédiation --------------------
    # Règle service_down active (un service surveillé arrêté → alerte).
    ALERT_SERVICE_DOWN_ENABLED = _get_bool("ALERT_SERVICE_DOWN_ENABLED", True)
    # Kill-switch global de l'auto-remédiation (redémarrage auto des services).
    # Même si un ServiceWatch a auto_restart=True, rien n'est lancé si False.
    REMEDIATION_AUTO_RESTART_ENABLED = _get_bool("REMEDIATION_AUTO_RESTART_ENABLED", True)
    # Garde-fous anti-boucle : délai mini entre 2 tentatives pour un même
    # (poste, service), et plafond de tentatives sur une fenêtre glissante.
    REMEDIATION_COOLDOWN_SECONDS = _get_int("REMEDIATION_COOLDOWN_SECONDS", 600)
    REMEDIATION_WINDOW_SECONDS = _get_int("REMEDIATION_WINDOW_SECONDS", 3600)
    REMEDIATION_MAX_ATTEMPTS = _get_int("REMEDIATION_MAX_ATTEMPTS", 3)
    # Délai max de la commande de remédiation (Restart-Service).
    REMEDIATION_COMMAND_TIMEOUT = _get_int("REMEDIATION_COMMAND_TIMEOUT", 120)

    # --- Admin initial ---------------------------------------------------
    ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@truesight.local")
    ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

    # --- Invitation des comptes (e-mail transactionnel Brevo) -------------
    # Un compte est créé SANS mot de passe : la personne reçoit un lien à usage
    # unique et choisit le sien. Aucun mot de passe ne circule par messagerie.
    # Si l'envoi n'est pas configuré, rien ne casse : l'administrateur récupère
    # le lien à l'écran et le transmet par le canal qu'il veut.
    BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "").strip()
    MAIL_SENDER_EMAIL = os.environ.get("MAIL_SENDER_EMAIL", "").strip()
    MAIL_SENDER_NAME = os.environ.get("MAIL_SENDER_NAME", "TrueSight").strip()
    # Les réponses arrivent ici : l'adresse d'expédition n'est pas relevée.
    MAIL_REPLY_TO = os.environ.get("MAIL_REPLY_TO", "").strip()
    MAIL_REPLY_TO_NAME = os.environ.get("MAIL_REPLY_TO_NAME", "").strip()
    INVITE_VALIDITY_DAYS = _get_int("INVITE_VALIDITY_DAYS", 7)
    # URL publique du dashboard, pour fabriquer le lien d'invitation. À défaut,
    # on la déduit de la requête (host_url) : correct derrière Traefik.
    PUBLIC_BASE_URL = os.environ.get(
        "PUBLIC_BASE_URL",
        ("https://" + os.environ.get("TRUESIGHT_HOST", "").strip()) if os.environ.get("TRUESIGHT_HOST", "").strip() else "",
    ).strip().rstrip("/")

    # --- Limite de troncature des sorties de commande (1 Mo) ------------
    COMMAND_OUTPUT_MAX_BYTES = 1024 * 1024

    # --- Commandes perdues (cf. command_expiry) --------------------------
    # Marge accordée à CHAQUE commande, en plus de son délai, avant de la
    # déclarer perdue : lancement du processus et envoi du résultat. Un résultat
    # arrivé après reste accepté et remplace le constat.
    COMMAND_RESULT_GRACE_SECONDS = _get_int("COMMAND_RESULT_GRACE_SECONDS", 60)

    # --- Activation du thread de fond -----------------------------------
    ENABLE_BACKGROUND_TASKS = _get_bool("ENABLE_BACKGROUND_TASKS", True)

    # --- Déploiement & mises à jour de l'agent --------------------------
    # Répertoire (sur volume Docker) où sont stockés les paquets de l'agent
    # (dossier onedir zippé + manifeste). Servi pour l'auto-update ET pour le
    # lien d'installation. Doit être persistant (volume), restreint au conteneur.
    AGENT_RELEASE_DIR = os.environ.get("AGENT_RELEASE_DIR", "/var/lib/truesight/releases")
    # Auto-update : si False, le heartbeat n'annonce jamais de nouvelle version
    # (utile pour geler le parc pendant une investigation).
    AGENT_AUTO_UPDATE_ENABLED = _get_bool("AGENT_AUTO_UPDATE_ENABLED", True)
    # Durée de validité par défaut d'un lien d'installation (jours).
    INSTALL_TOKEN_TTL_DAYS = _get_int("INSTALL_TOKEN_TTL_DAYS", 7)
    # Taille maxi d'un téléversement (Mo) — borne MAX_CONTENT_LENGTH. Le paquet
    # agent (onedir PyInstaller zippé) pèse ~50-120 Mo ; on prévoit large.
    MAX_UPLOAD_MB = _get_int("MAX_UPLOAD_MB", 512)
    MAX_CONTENT_LENGTH = MAX_UPLOAD_MB * 1024 * 1024

    # --- Copilote IA (API compatible OpenAI / Chat Completions) ---------
    # Clé API. VIDE => le Copilote est désactivé (aucun appel sortant, onglet masqué).
    OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
    # URL de base d'une API compatible OpenAI. Par défaut l'API OpenAI publique.
    # Pointer vers un Ollama local (http://hote:11434/v1) bascule le Copilote en
    # 100 % auto-hébergé sans aucun autre changement de code.
    OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
    # Modèle utilisé (doit supporter le « function calling »). À régler selon la clé.
    OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o").strip()
    # Nom du paramètre de limite de tokens. Les modèles récents OpenAI (GPT-5 /
    # o-series) exigent « max_completion_tokens » et refusent « max_tokens » (400).
    # Pour un serveur compatible OpenAI ancien / Ollama, poser « max_tokens ».
    OPENAI_MAX_TOKENS_PARAM = os.environ.get("OPENAI_MAX_TOKENS_PARAM", "max_completion_tokens").strip()
    # Bornes du Copilote (maîtrise coût / latence sous le --timeout 300 de gunicorn).
    # NB : pour un modèle « raisonnement » (GPT-5/o-series), les tokens de
    # raisonnement s'imputent sur ce budget — prévoir large (>= 4000).
    AI_MAX_TOOL_ITERS = _get_int("AI_MAX_TOOL_ITERS", 8)
    AI_MAX_TOKENS = _get_int("AI_MAX_TOKENS", 4000)

    # --- Pointeuses ZKTeco ---------------------------------------------------
    # Clé Fernet (urlsafe base64) qui chiffre le jeton Odoo et la Comm Key en base.
    # Vide : les secrets ne peuvent être ni écrits ni lus.
    POINTEUSES_KEY = os.environ.get("POINTEUSES_KEY", "").strip()
    POINTEUSES_ENABLED = _get_bool("POINTEUSES_ENABLED", True)


class TestConfig(Config):
    """Configuration dédiée aux tests (SQLite en mémoire, pas de thread)."""

    SQLALCHEMY_DATABASE_URI = "sqlite+pysqlite:///:memory:"
    SQLALCHEMY_ENGINE_OPTIONS = {}
    TESTING = True
    SESSION_COOKIE_SECURE = False
    SECRET_KEY = "test-secret-key"
    # Clé Fernet fixe (test uniquement).
    POINTEUSES_KEY = "Vrb5YxiVVYn0pG1h9mUUzUQ3fE0Wm1qXwT1p8bQe3sA="
    ENROLLMENT_TOKEN = "test-enrollment-token"
    ADMIN_EMAIL = "admin@test.local"
    ADMIN_PASSWORD = "test-admin-password"
    ENABLE_BACKGROUND_TASKS = False
    N8N_WEBHOOK_URL = ""
    TRUST_PROXY = False
    # Plafond d'attente très court en test : un ?wait= mal borné ne peut pas
    # figer la suite pendant 25 s.
    COMMANDS_LONGPOLL_MAX_SECONDS = 2
    # Copilote IA désactivé par défaut en test (déterminisme : ignore un
    # OPENAI_API_KEY éventuellement présent dans l'environnement de la CI).
    OPENAI_API_KEY = ""
    # Répertoire de paquets surchargé par les tests (tmp_path) au besoin.
    AGENT_RELEASE_DIR = os.environ.get("AGENT_RELEASE_DIR", "")
