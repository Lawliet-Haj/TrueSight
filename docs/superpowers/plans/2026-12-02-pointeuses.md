# Pointeuses ZKTeco lues par TrueSight — plan de construction

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal :** les pointeuses ZKTeco d'un site remontent leurs pointages dans Odoo par un PC du site que
TrueSight choisit, avec bascule automatique sur le PC suivant.

**Architecture :** le serveur TrueSight garde les pointeuses, choisit un PC candidat à son battement et
lui remet une tâche ; l'agent 1.6.0 lance le programme à part `truesight-pointeuse.exe` (pyzk, GPL-2.0)
pour lire la pointeuse, envoie lui-même les pointages à l'API Odoo existante, puis rend un compte rendu.
Aucun pointage n'est gardé dans TrueSight ; rien ne change dans Odoo.

**Tech Stack :** serveur Flask 3 / SQLAlchemy 2 / PostgreSQL (tests SQLite mémoire), `cryptography`
(Fernet) ; agent Python 3.12 Windows (requests, psutil), PyInstaller onedir ; pyzk 0.9 dans le seul
programme `truesight-pointeuse`.

**Spec :** `docs/superpowers/specs/2026-12-01-pointeuses-design.md` (à lire avec ce plan).

## Global Constraints

- Dépôt : `C:\Users\Haja\Documents\MCM_odoo\parc-monitoring` (branche `main`). JAMAIS le dépôt Odoo `MCM`.
- Tests serveur : `cd server; .venv\Scripts\python -m pytest tests -q`. Tests agent : `cd agent; .venv\Scripts\python -m pytest tests -q`.
- Chaque commit se termine par la ligne `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>` ; message multi-lignes par fichier + `git commit -F`.
- Aucun changement dans Odoo. API Odoo utilisée telle quelle : `GET /pointage/pointeuse/api/v1/hello`, `POST …/sync`, Bearer = jeton de la pointeuse, 500 pointages au plus par envoi.
- Aucun pointage ni nom de personne stocké dans TrueSight (serveur) ni écrit sur disque par l'agent. Le jeton Odoo et la Comm Key : chiffrés en base, jamais journalisés, jamais dans l'audit, jamais dans une réponse d'API sauf la tâche remise au PC choisi ; jamais passés au programme `truesight-pointeuse` (le jeton) ; jamais en ligne de commande (la Comm Key passe par l'entrée standard).
- Valeurs de la spec : intervalle 5 min ; réservation 4 min (240 s) ; PC « en ligne » = battement depuis moins de 90 s ; agent ≥ 1.6.0 ; pauses 5 min (`odoo_injoignable`, `pointeuse_erreur`), 15 min (`pointeuse_injoignable`, sans compte rendu), 24 h après 3 `pointeuse_injoignable` d'affilée sans aucune réussite ; alerte « En échec » après 1 h (réglable) ; alerte mémoire à 90 % ; tentatives gardées 30 jours ; connexion à la pointeuse 10 s ; tâche abandonnée 30 s avant la fin de la réservation ; port 4370 ; adresse Odoo `https://` obligatoire ; pyzk **0.9** figée.
- Décision du plan (remplace le `SELECT … FOR UPDATE SKIP LOCKED` de la spec, même but, testable sous SQLite) : la réservation se prend par un `UPDATE … WHERE lease_until IS NULL` conditionnel, réussie seulement si `rowcount == 1`.
- Décision du plan (précise « toutes les tentatives échouent depuis plus d'1 h ») : la période d'échec repart de zéro si deux tentatives échouées sont séparées de plus de 30 min (personne n'a essayé entre les deux).
- Remise à l'heure de la pointeuse : désactivée par défaut, jamais faite sans `set_clock = true`.
- Pas de nouvelle icône : le rail utilise le symbole existant `#i-clock`.

## Review Focus

1. **Mise à jour automatique pendant une lecture** : `truesight-pointeuse.exe` tourne et verrouille ses fichiers → la copie échoue et la mise à jour revient en arrière. Attendu : le script de mise à jour et l'installeur arrêtent aussi `truesight-pointeuse.exe` (test en tâche 10, contrôle en tâche 11).
2. **Grosse mémoire (70 000 à 100 000 pointages) par le tuyau stdout** : JSON de plusieurs Mo. Attendu : ni blocage ni troncature (test avec un vrai sous-processus en tâche 9).
3. **Compte rendu d'une tâche périmée** (pointeuse supprimée, réservation expirée puis reprise par un autre PC, rejeu) : attendu 404/409 sans rien casser ni écraser l'état du nouveau PC (tests en tâche 4).
4. **Valeurs collées avec espaces / barre finale** (`" https://x.odoo.com/ "`, jeton avec retour à la ligne, IP avec espace) : attendu nettoyées à l'enregistrement, pas un 401 plus tard (tests en tâche 5).
5. **Deux pointeuses confiées au même PC** : la seconde attend la première ; si sa réservation est presque finie quand vient son tour, attendu : compte rendu `pointeuse_erreur` « délai » sans lire la pointeuse (test en tâche 10).

---

### Task 1 : données, secrets et réglages du serveur

**Files :**
- Modify : `server/app/models.py` (nouvelles classes après `RemoteSession`), `server/app/migrations.py`, `server/app/config.py`, `server/requirements.txt`, `server/app/api_dashboard.py` (suppression d'un emplacement)
- Create : `server/app/pointeuse_crypto.py`
- Test : `server/tests/test_pointeuses.py` (nouveau ; copier les fixtures `app`, `client`, `admin_session`, `_reset_enroll_rate_limit` et les helpers `_enroll`, `_auth` de `tests/test_api.py`)

**Interfaces :**
- Produces (models) :
  - `Pointeuse` (table `pointeuses`) : `id` uuid ; `name` text non nul ; `site_id` uuid FK `sites.id` **ondelete RESTRICT**, non nul ; `ip` text ; `port` int = 4370 ; `comm_key_enc` text null ; `odoo_url` text ; `odoo_token_enc` text ; `interval_min` int = 5 ; `set_clock` bool = False ; `clock_threshold_s` int = 60 ; `alert_after_min` int = 60 ; `active` bool = True ; `blocked` bool = False ; `blocked_message` text ; `test_requested` bool = False ; `holder_agent_id` uuid FK agents SET NULL (titulaire) ; `lease_agent_id` uuid FK agents SET NULL ; `lease_until` tz ; `lease_job_id` uuid ; `next_due_at` tz ; `last_success_at` tz ; `last_clock_offset_s` int ; `record_count` int ; `record_capacity` int ; `user_count` int ; `fingerprint` text ; `serial` text ; `device_name` text ; `firmware` text ; `failing_since` tz ; `last_failure_at` tz ; `waiting_since` tz ; `alert_failure_at` tz ; `alert_memory_at` tz ; `alert_blocked_at` tz ; `created_at` tz.
  - `PointeusePc` (table `pointeuse_pc`, clé (`pointeuse_id`, `agent_id`), FK CASCADE des deux côtés) : `last_ok_at`, `last_fail_at`, `last_fail_kind`, `consecutive_unreachable` int = 0, `pause_until`.
  - `PointeuseTentative` (table `pointeuse_tentatives`) : `id` uuid (= `job_id`) ; `pointeuse_id` FK CASCADE ; `agent_id` FK SET NULL ; `kind` (`sync`|`test`) ; `status` (`running`|`ok`|`error`|`no_report`) ; `error_kind` ; `message` ; `started_at` ; `finished_at` ; `sent`, `created`, `already`, `anomalies`, `bad_clock` int ; `clock_offset_s` int ; `clock_set` bool ; `full_resend` bool ; `record_count` int ; `duration_s` numeric.
  - `Agent.local_ipv4` : `JSONType` (l'alias déjà utilisé par `Alert.context`), liste de `"a.b.c.d/nn"`, via `ALTER TABLE agents ADD COLUMN IF NOT EXISTS local_ipv4 jsonb` dans `ensure_schema()`.
- Produces (`pointeuse_crypto.py`) : `class SecretKeyMissing(RuntimeError)` ; `encrypt_secret(plain: str) -> str` ; `decrypt_secret(token: str) -> str` ; `secrets_available() -> bool`. Clé = `current_app.config["POINTEUSES_KEY"]` (clé Fernet urlsafe base64).
- Produces (config) : `Config.POINTEUSES_KEY = os.environ.get("POINTEUSES_KEY", "").strip()`, `Config.POINTEUSES_ENABLED = _get_bool("POINTEUSES_ENABLED", True)` ; `TestConfig.POINTEUSES_KEY` = une clé Fernet fixe écrite en dur.

- [ ] **Step 1 : écrire les tests qui échouent**

```python
def test_secret_roundtrip(app):
    with app.app_context():
        from app.pointeuse_crypto import encrypt_secret, decrypt_secret
        enc = encrypt_secret("jeton-odoo-123")
        assert "jeton-odoo-123" not in enc
        assert decrypt_secret(enc) == "jeton-odoo-123"

def test_secret_key_missing(app):
    app.config["POINTEUSES_KEY"] = ""
    with app.app_context():
        from app.pointeuse_crypto import encrypt_secret, secrets_available, SecretKeyMissing
        assert secrets_available() is False
        with pytest.raises(SecretKeyMissing):
            encrypt_secret("x")

def test_site_with_pointeuse_cannot_be_deleted(admin_session, app):
    # crée un site + une Pointeuse directement en base, puis DELETE /api/v1/sites/<id>
    ...
    assert resp.status_code == 409
```

- [ ] **Step 2 : lancer `pytest tests/test_pointeuses.py -q`** — attendu : ÉCHEC (module `pointeuse_crypto` absent).
- [ ] **Step 3 : implémenter** les trois modèles, la colonne `local_ipv4`, la ligne `ensure_schema`, `pointeuse_crypto.py`, les deux réglages, `cryptography==43.0.3` dans `server/requirements.txt` ; dans `delete_site` (`api_dashboard.py`) : 409 `{"error": "des pointeuses utilisent cet emplacement"}` s'il existe une `Pointeuse` avec ce `site_id`.
- [ ] **Step 4 : relancer les tests du fichier puis toute la suite serveur** — attendu : tout vert.
- [ ] **Step 5 : commit** `feat(pointeuses): tables, secrets chiffrés et réglages du serveur`.

### Task 2 : IP locales des postes

**Files :**
- Modify : `server/app/api_agent.py` (`heartbeat`), `server/app/api_dashboard.py` (`get_agent` : ajouter `"local_ipv4"` à l'objet agent renvoyé), `server/app/static/js/agent_detail.js` (afficher « IP locales » à côté des adresses MAC)
- Test : `server/tests/test_pointeuses.py`

**Interfaces :**
- Consumes : `Agent.local_ipv4` (tâche 1).
- Produces : le battement accepte `local_ipv4: list[str]` ; chaque entrée validée par `ipaddress.ip_interface` (IPv4 seulement, 16 au plus, chaînes invalides ignorées) ; absent = colonne inchangée.

- [ ] **Step 1 : tests**

```python
def test_heartbeat_stores_local_ipv4(client, app):
    aid, tok = _enroll(client)
    client.post(f"/api/v1/agents/{aid}/heartbeat", headers=_auth(tok),
                json={"metrics": {}, "local_ipv4": ["10.216.1.129/24", "pas-une-ip", "fe80::1/64"]})
    with app.app_context():
        assert db.session.get(Agent, uuid.UUID(aid)).local_ipv4 == ["10.216.1.129/24"]

def test_heartbeat_without_local_ipv4_keeps_previous(client, app): ...  # 2e battement sans la clé → inchangé

def test_agent_detail_exposes_local_ipv4(admin_session, client): ...  # GET /api/v1/agents/<id> → agent["local_ipv4"]
```

- [ ] **Step 2 : lancer** — attendu : ÉCHEC.
- [ ] **Step 3 : implémenter** (helper `_clean_local_ipv4(raw) -> list[str] | None` dans `api_agent.py`).
- [ ] **Step 4 : relancer** — attendu : vert.
- [ ] **Step 5 : commit** `feat(agents): IP locales des postes, sur la fiche poste`.

### Task 3 : choix du PC et remise des tâches

**Files :**
- Create : `server/app/pointeuse_scheduler.py`
- Modify : `server/app/api_agent.py` (`heartbeat` : clé `"pointeuse_jobs"` dans la réponse, seulement si non vide)
- Test : `server/tests/test_pointeuses.py`

**Interfaces :**
- Consumes : modèles (tâche 1), `releases.parse_version`, `pointeuse_crypto.decrypt_secret`.
- Produces (constantes) : `ONLINE_SECONDS = 90`, `LEASE_SECONDS = 240`, `MIN_AGENT_VERSION = (1, 6, 0)`.
- Produces : `candidates(p: Pointeuse, now: datetime) -> list[Agent]` — agents actifs, même `site_id`, `parse_version(agent_version) >= MIN_AGENT_VERSION`, `last_seen_at >= now - 90 s`, une entrée de `local_ipv4` dont le réseau contient `p.ip`, sans `PointeusePc.pause_until > now` ; version illisible (`parse_version` → `None`) = exclu ; triés par la clé `(agent.id != p.holder_agent_id, last_ok is None, -(last_ok.timestamp() if last_ok else 0), (agent.hostname or "").lower())` où `last_ok` = `PointeusePc.last_ok_at` de ce PC.
- Produces : `off_network_online(p, now) -> list[Agent]` — agents en ligne du site, ≥ 1.6.0, dont aucune IP n'est sur le réseau de la pointeuse.
- Produces : `is_due(p, now) -> bool` — `active and not blocked and lease_until is None and (test_requested or next_due_at is None or next_due_at <= now)`.
- Produces : `jobs_for_agent(agent: Agent, now: datetime) -> list[dict]` — appelle d'abord `expire_leases(now)` (tâche 4 ; d'ici là, une fonction vide du même nom) ; rien si `POINTEUSES_ENABLED` est faux ; pour chaque pointeuse due de l'emplacement de l'agent dont il est `candidates(...)[0]` : réservation par `UPDATE pointeuses SET lease_agent_id, lease_until = now + 240 s, lease_job_id, waiting_since = NULL, test_requested = false WHERE id = :id AND lease_until IS NULL` (`rowcount == 1`, sinon on passe), création d'une `PointeuseTentative(status="running")`, puis la tâche :
  `{job_id, kind, pointeuse_id, name, ip, port, comm_key, odoo_url, odoo_token, set_clock, clock_threshold_s, deadline, previous_fingerprint, previous_record_count}` — `kind = "test"` si `test_requested` (alors sans `odoo_url` ni `odoo_token`), `deadline` en ISO UTC `"…Z"`, `comm_key` entier (0 si absente).

- [ ] **Step 1 : tests** (helpers : `_pointeuse(app, site, ip="10.216.1.21", **kw)` qui crée une pointeuse avec le jeton `"jeton-odoo-123"` chiffré ; `_agent_online(client, app, site, ipv4, version="1.6.0", hostname=…) -> (agent_id, token)` qui enrôle avec ce `hostname`/`agent_version`, range dans l'emplacement et envoie un battement avec `local_ipv4` ; `hb(name) -> dict` qui renvoie le JSON d'un nouveau battement du PC `name`)

```python
def test_job_given_to_first_candidate_only(client, app):
    # deux PC 10.216.1.x en ligne, aucun titulaire → ordre par nom : "A-PC" reçoit, "B-PC" non
    assert [j["pointeuse_id"] for j in hb("A-PC")["pointeuse_jobs"]] == [pid]
    assert "pointeuse_jobs" not in hb("B-PC")

def test_job_payload_has_token_and_deadline(client, app):
    job = hb("A-PC")["pointeuse_jobs"][0]
    assert job["odoo_token"] == "jeton-odoo-123" and job["kind"] == "sync" and job["deadline"].endswith("Z")

def test_candidates_filters(app):
    # exclus : autre emplacement, 1.5.14, vu il y a 120 s, IP 192.168.1.10/24, en pause jusqu'à now+5 min
    assert [a.hostname for a in candidates(p, now)] == ["OK-PC"]

def test_holder_first_then_previous_successes(app): ...  # titulaire, puis last_ok le plus récent, puis les autres par nom

def test_lease_taken_once(app):
    # deux appels jobs_for_agent pour le même PC sans compte rendu → la 2e liste est vide
    ...

def test_switch_off_gives_no_job(client, app):
    app.config["POINTEUSES_ENABLED"] = False
    assert "pointeuse_jobs" not in hb("A-PC")

def test_test_request_gives_test_job_without_token(client, app):
    # test_requested = True → kind "test", pas de clé odoo_token ni odoo_url ; test_requested repasse à False
    ...
```

- [ ] **Step 2 : lancer** — attendu : ÉCHEC.
- [ ] **Step 3 : implémenter** `pointeuse_scheduler.py` et l'ajout au battement (`jobs_for_agent(agent, utcnow())` après le `commit` existant).
- [ ] **Step 4 : relancer** — attendu : vert.
- [ ] **Step 5 : commit** `feat(pointeuses): choix du PC et remise des tâches au battement`.

### Task 4 : comptes rendus, bascule et alertes

**Files :**
- Modify : `server/app/pointeuse_scheduler.py`, `server/app/api_agent.py` (nouvelle route), `server/app/tasks.py` (boucle de 60 s et purge quotidienne)
- Create : `server/app/pointeuse_alerts.py`
- Test : `server/tests/test_pointeuses.py`

**Interfaces :**
- Consumes : tâche 3 ; `alerts._notify_n8n(app, alert_type, hostname, agent_id, value, threshold)`.
- Produces (constantes) : `PAUSES = {"pointeuse_injoignable": 900, "odoo_injoignable": 300, "pointeuse_erreur": 300, "no_report": 900}`, `OFF_NETWORK_AFTER = 3`, `OFF_NETWORK_PAUSE = 86400`, `FAILURE_GAP_SECONDS = 1800`, `MEMORY_ALERT_RATIO = 0.90`, `BLOCKING_KINDS = {"pointeuse_refuse", "odoo_refuse"}`, `TENTATIVES_RETENTION_DAYS = 30`.
- Produces : `handle_report(agent: Agent, job_id: uuid.UUID, body: dict, now: datetime) -> tuple[dict, int]` ; route `POST /api/v1/agents/<agent_id>/pointeuse-jobs/<job_id>` (`@agent_required`) qui l'appelle. 404 si la tentative n'existe pas ; 409 si elle n'est pas à cet agent ou n'est plus `running`. Corps attendu = spec § 6.4.
- Produces : `expire_leases(now) -> int` (tentatives `running` dont la réservation est dépassée → `no_report`, pause 15 min du PC, réservation libérée, échec enregistré) ; `refresh_waiting(now) -> None` (`waiting_since` posé pour une pointeuse due sans candidat, effacé sinon) ; `state_of(p, now) -> str` parmi `"inactive"`, `"bloquee"`, `"echec"`, `"attente"`, `"a_jour"` (dans cet ordre de priorité ; `"echec"` = `failing_since` non nul ; `"attente"` = `waiting_since` non nul) ; `purge_tentatives(now) -> int`.
- Produces (`pointeuse_alerts.py`) : `raise_alert(p: Pointeuse, kind: str, value, threshold) -> None` — `kind` ∈ `"echec"` (champ `alert_failure_at`), `"memoire"` (`alert_memory_at`), `"reglage"` (`alert_blocked_at`) ; pose le champ une seule fois (rien si déjà posé) et appelle `_notify_n8n(current_app, f"pointeuse_{kind}", p.name, None, value, threshold)` ; `clear_alert(p, kind) -> None`.
- Règles (code de `handle_report` et `expire_leases`) :
  - réussite (`sync`) : `holder_agent_id` = l'agent ; `PointeusePc.last_ok_at = now`, `consecutive_unreachable = 0`, `pause_until = None` ; `last_success_at = now` ; `next_due_at = now + interval_min` ; `failing_since = last_failure_at = None` ; copie `serial`, `device_name`, `firmware`, `record_count`, `record_capacity`, `user_count`, `fingerprint`, `last_clock_offset_s` ; `clear_alert(p, "echec")` ; si `record_capacity` et `record_count / record_capacity >= 0.90` → `raise_alert(p, "memoire", …)`, sinon `clear_alert(p, "memoire")`.
  - réussite (`test`) : copie seulement les champs de la pointeuse lue ; ni titulaire, ni `next_due_at`.
  - échec : pause du PC selon `PAUSES` ; `pointeuse_injoignable` incrémente `consecutive_unreachable` et, à 3 sans aucun `last_ok_at`, pause 24 h ; `next_due_at = now` ; période d'échec : `failing_since = now` si nul ou si `now - last_failure_at > 1800 s`, puis `last_failure_at = now` ; si `now - failing_since >= alert_after_min` → `raise_alert(p, "echec", …)`.
  - `error_kind` ∈ `BLOCKING_KINDS` : `blocked = True`, `blocked_message = message`, `raise_alert(p, "reglage", …)` ; pas de pause du PC.
  - toujours : tentative close (`status`, champs du corps, `finished_at`), réservation libérée.
- `tasks._run_loop` : à chaque cycle, dans un `app_context`, `expire_leases(utcnow())` puis `refresh_waiting(utcnow())` (dans un `try` comme les autres blocs) ; la purge quotidienne appelle aussi `purge_tentatives`.

- [ ] **Step 1 : tests**

```python
def test_success_sets_holder_and_next_due(...):   # next_due_at == now + 5 min ; holder = A ; tentative "ok"
def test_unreachable_pauses_pc_and_next_takes_over(...):
    # A rend pointeuse_injoignable → pause 15 min ; au battement suivant de B, B reçoit la tâche
def test_three_unreachable_without_success_is_off_network(...):  # pause_until == now + 24 h
def test_no_report_expires_lease_and_next_takes_over(...):
    # expire_leases(now + 241 s) → tentative "no_report", A en pause 15 min, B reçoit la tâche
def test_blocking_kind_blocks_and_alerts(monkeypatch, ...):
    # odoo_refuse → blocked, plus de tâche, _notify_n8n appelé une fois avec "pointeuse_reglage"
def test_failure_alert_after_one_hour_of_real_attempts(monkeypatch, ...):
    # échecs à t, t+15 min, … t+60 min → alerte à t+60 min seulement, une seule fois
def test_failure_period_restarts_after_30_min_gap(monkeypatch, ...):
    # échec à 18:00 puis échec le lendemain 08:00 → failing_since = 08:00, aucune alerte
def test_success_clears_failure_alert(...):            # alert_failure_at et failing_since repassent à None
def test_memory_alert_at_90_percent(monkeypatch, ...):   # 90 000 / 100 000 → alerte « memoire »
def test_report_unknown_job_404_foreign_or_closed_409(...):
def test_report_after_pointeuse_deleted_404(...):        # Review Focus 3
def test_late_report_after_takeover_does_not_touch_new_lease(...):  # Review Focus 3
def test_waiting_since_set_without_candidate_and_no_alert(...):    # 3 jours sans PC → state "attente", n8n jamais appelé
def test_purge_tentatives_older_than_30_days(...):
```

- [ ] **Step 2 : lancer** — attendu : ÉCHEC.
- [ ] **Step 3 : implémenter** (remplacer la fonction vide `expire_leases` de la tâche 3).
- [ ] **Step 4 : relancer le fichier puis toute la suite serveur** — attendu : vert.
- [ ] **Step 5 : commit** `feat(pointeuses): comptes rendus, bascule sur le PC suivant, alertes`.

### Task 5 : API du tableau de bord

**Files :**
- Create : `server/app/api_pointeuses.py` (blueprint `api_pointeuses`, préfixe `/api/v1`) ; l'enregistrer dans `server/app/__init__.py`
- Test : `server/tests/test_pointeuses.py`

**Interfaces :**
- Consumes : tâches 1, 3, 4 ; `security.admin_required`, `superadmin_required`, `write_audit`.
- Produces :
  - `GET /pointeuses` (admin) → `{"pointeuses": [{id, name, site:{id,name}, ip, port, state, last_success_at, holder:{id,hostname}|null, last_clock_offset_s, record_count, record_capacity, waiting_since, failing_since, blocked_message, has_comm_key, set_clock, active}]}` triées par emplacement puis nom. Ni jeton ni Comm Key.
  - `GET /pointeuses/<id>` (admin) → même objet + réglages (`odoo_url`, `interval_min`, `clock_threshold_s`, `alert_after_min`, `has_token`) + `candidates` (ordre de `candidates()` : hostname, rôle `titulaire`/`candidat`, `pause_until`, `last_ok_at`, `last_fail_kind`) + `off_network_online` (hostnames) + `tentatives` (50 dernières, plus récentes d'abord).
  - `POST /pointeuses` (superadmin) champs `name, site_id, ip, port, comm_key, odoo_url, odoo_token, interval_min, set_clock, clock_threshold_s, alert_after_min, active` ; `PATCH /pointeuses/<id>` (superadmin) mêmes champs sauf `odoo_token` (`comm_key: ""` retire la clé) ; `POST /pointeuses/<id>/token` (superadmin) `{odoo_token}` ; `DELETE /pointeuses/<id>` (superadmin).
  - `POST /pointeuses/<id>/sync-now` (admin) → `next_due_at = now` ; `POST /pointeuses/<id>/test` (admin) → `test_requested = True` ; `POST /pointeuses/<id>/unblock` (admin) → `blocked = False`, `blocked_message = None`, `next_due_at = now`, `clear_alert(p, "reglage")`.
  - Validation : `name` non vide ; `site_id` existant ; `ip` = IPv4 valide ; `port` 1-65535 ; `odoo_url` commence par `https://` (sinon 400 « adresse Odoo en https:// obligatoire ») ; `interval_min` 1-60 ; `clock_threshold_s` 10-3600 ; `alert_after_min` 15-1440 ; `comm_key` entier 0-999999 ou vide. Nettoyage avant validation : `strip()` partout, barre finale retirée de `odoo_url`, espaces et retours à la ligne retirés du jeton.
  - 503 `{"error": "POINTEUSES_KEY manquante"}` à la création / au changement de jeton si `secrets_available()` est faux.
  - Audit : `pointeuse.create`, `pointeuse.update` (noms des champs changés, jamais les valeurs secrètes), `pointeuse.token` (« jeton changé »), `pointeuse.delete`, `pointeuse.sync_now`, `pointeuse.test`, `pointeuse.unblock`.

- [ ] **Step 1 : tests**

```python
def test_viewer_cannot_list_admin_can(...):
def test_admin_cannot_create_superadmin_can(...):
def test_create_cleans_pasted_values(...):  # Review Focus 4
    # odoo_url " https://x.odoo.com/ " → "https://x.odoo.com" ; token "abc\n" → "abc" (déchiffré) ; ip " 10.216.1.21 " → "10.216.1.21"
def test_create_refuses_http_url_and_bad_ip(...):     # 400
def test_token_never_in_responses_nor_audit(...):
    # le jeton en clair n'apparaît dans aucune réponse GET/POST/PATCH ni dans audit_log.details
def test_token_change(...):            # POST /token → nouveau jeton déchiffré en base ; audit "pointeuse.token" sans la valeur
def test_patch_comm_key_empty_removes_it(...):   # comm_key "" → comm_key_enc None, has_comm_key False
def test_sync_now_test_unblock(...):   # next_due_at == now ; test_requested True ; blocked False et alert_blocked_at None
def test_missing_key_503(...):         # POINTEUSES_KEY vide → POST /pointeuses et POST /token → 503
```

- [ ] **Step 2 : lancer** — attendu : ÉCHEC.
- [ ] **Step 3 : implémenter.**
- [ ] **Step 4 : relancer** — attendu : vert.
- [ ] **Step 5 : commit** `feat(pointeuses): API du tableau de bord (réglages, actions, audit)`.

### Task 6 : page Pointeuses

**Files :**
- Modify : `server/app/web.py` (routes `/pointeuses` et `/pointeuses/<pointeuse_id>`, décorées `@admin_required` comme `audit_page`, rendu avec `user=g.user`), `server/app/templates/base.html` (lien du rail après « Alertes », `#i-clock`, visible pour `admin` et `superadmin` comme l'audit)
- Create : `server/app/templates/pointeuses.html`, `server/app/templates/pointeuse_detail.html`, `server/app/static/js/pointeuses.js`, `server/app/static/js/pointeuse_detail.js`
- Test : `server/tests/test_pointeuses.py`

**Interfaces :**
- Consumes : API de la tâche 5.
- Produces : liste par emplacement (colonnes de la spec § 6.5, état en pastille : « À jour », « En attente d'un PC depuis … », « En échec depuis … », « Bloquée : réglage », « Inactive » ; remplissage mémoire en %) ; formulaire de création pour un superadmin ; fiche : réglages modifiables (superadmin), « Changer le jeton » (champ mot de passe, jamais pré-rempli), PC candidats avec rôle et pause, ligne « PC en ligne hors du réseau de la pointeuse : … », 50 tentatives, boutons « Synchroniser maintenant », « Tester la lecture », « Remettre en route » (ce dernier seulement si bloquée). Rafraîchissement toutes les 15 s comme `alerts.js`. Style : classes existantes de `app.css`.

- [ ] **Step 1 : tests de rendu**

```python
def test_pointeuses_pages_render_for_admin(admin_session, ...):   # 200, "Pointeuses" dans le HTML
def test_pointeuses_link_in_rail_for_admin(admin_session, ...):   # href="/pointeuses" dans la page d'accueil
```

- [ ] **Step 2 : lancer** — attendu : ÉCHEC.
- [ ] **Step 3 : implémenter** les routes, gabarits et scripts.
- [ ] **Step 4 : relancer la suite serveur** — attendu : vert. Puis lancer le serveur en local (`cd server; .venv\Scripts\flask --app app run`), se connecter, créer une pointeuse factice et regarder la liste et la fiche en thème sombre et clair.
- [ ] **Step 5 : commit** `feat(pointeuses): page Pointeuses du tableau de bord`.

### Task 7 : programme de lecture `truesight-pointeuse` (GPL-2.0)

**Files :**
- Create : `agent/truesight_pointeuse/__init__.py`, `agent/truesight_pointeuse/__main__.py`, `agent/truesight_pointeuse/lecture.py`, `agent/truesight_pointeuse/COPYING` (texte officiel https://www.gnu.org/licenses/old-licenses/gpl-2.0.txt), `agent/truesight_pointeuse/README.md` (rôle, licence, entrée/sortie), `agent/run_pointeuse.py` (point d'entrée PyInstaller, import absolu de `truesight_pointeuse.__main__.main`)
- Modify : `agent/requirements.txt` (`pyzk==0.9`, commentaire : utilisé SEULEMENT par `truesight_pointeuse`)
- Test : `agent/tests/test_truesight_pointeuse.py`

**Interfaces :**
- Ce paquet n'importe RIEN de `truesight_agent`, et `truesight_agent` n'importe jamais `zk` ni `truesight_pointeuse` (deux programmes séparés).
- Produces : `run(request: dict, zk_factory=None, monotonic=time.monotonic) -> dict` dans `lecture.py` (`zk_factory=None` → `zk.ZK`) ; `main(argv=None, stdin=sys.stdin, stdout=sys.stdout) -> int` dans `__main__.py` : lit un JSON sur l'entrée, écrit UN JSON sur la sortie, code 0 dès qu'un JSON est écrit, 2 si l'entrée est illisible.
- Entrée : `{ip, port, comm_key, timeout_s, mode: "lecture"|"identification", target_device_time: "YYYY-MM-DD HH:MM:SS"|null, set_clock: bool, clock_threshold_s: int}`.
- Sortie : `{ok, error_kind, message, serial, device_name, firmware, platform, device_time, clock_offset_s, clock_set, record_count, record_capacity, user_count}` + en mode `lecture` seulement `users: [{user_id, name}]` et `records: [{user_id, time, verify, state}]` (ordre de la pointeuse ; `time` au format `"%Y-%m-%d %H:%M:%S"` ; `verify` = `status` pyzk, `state` = `punch` pyzk).
- Lecture : `ZK(ip, port=port, timeout=timeout_s, password=comm_key, ommit_ping=True).connect()` ; série, nom, firmware, plateforme ; `read_sizes()` → `records`, `rec_cap`, `users` ; en `lecture` : `get_users()`, `get_attendance()` ; l'heure EN DERNIER ; écart = heure de la pointeuse − (`target_device_time` + temps écoulé depuis le début de `run`) ; `set_time(juste)` seulement si `set_clock` et `abs(écart) > clock_threshold_s`, puis relire l'heure ; `disconnect()` dans un `finally`.
- Erreurs (vérifier les noms dans le source de pyzk 0.9 installé) : connexion impossible / délai / réseau → `pointeuse_injoignable` ; réponse « Unauthenticated » (Comm Key) → `pointeuse_refuse` ; toute autre exception → `pointeuse_erreur` ; `message` = texte court de l'exception.

- [ ] **Step 1 : tests avec un faux objet ZK** (classe `FakeConn` : série, utilisateurs, pointages, heure réglable, compteur d'appels à `set_time`)

```python
def test_lecture_returns_users_and_records_in_device_order(): ...
def test_identification_has_counts_but_no_names_nor_records():
    out = run({**REQ, "mode": "identification"}, zk_factory=fake)
    assert "users" not in out and "records" not in out and out["user_count"] == 3
def test_clock_not_set_by_default(): ...                 # set_clock False, écart 3600 s → set_time jamais appelé
def test_clock_set_only_above_threshold(): ...           # écart 30 s / seuil 60 → non ; écart 120 s → oui, clock_set True
def test_unreachable_unauthenticated_and_other_errors(): ...   # trois natures d'erreur
def test_main_reads_stdin_writes_one_json(): ...         # main() avec StringIO ; code 0 ; code 2 sur entrée illisible
def test_disconnect_always_called(): ...
```

- [ ] **Step 2 : lancer `pytest tests/test_truesight_pointeuse.py -q`** — attendu : ÉCHEC.
- [ ] **Step 3 : implémenter** (installer `pyzk==0.9` dans `agent\.venv`).
- [ ] **Step 4 : relancer** — attendu : vert.
- [ ] **Step 5 : commit** `feat(pointeuse): programme de lecture à part, pyzk 0.9, GPL-2.0`.

### Task 8 : logique d'envoi à Odoo (reprise du relais)

**Files :**
- Create : `agent/truesight_agent/pointeuse/__init__.py`, `agent/truesight_agent/pointeuse/envoi.py`
- Test : `agent/tests/test_pointeuse_envoi.py`

**Interfaces :**
- Reprend la logique de `MCM/addons_project/mcm_pointage_zkteco/relais/relais_pointeuse.py` (`plausible`, `preparer`, `premier_a_envoyer`, boucle d'envoi par lots), sur des dictionnaires (sortie du programme de lecture) au lieu d'objets pyzk. C'est notre code, pas celui de pyzk.
- Produces : `FORMAT = "%Y-%m-%d %H:%M:%S"`, `LOT = 500` ;
  `plausible(moment: datetime, debut: datetime, maintenant: datetime) -> bool` ;
  `premier_a_envoyer(records: list[dict], reprise: datetime, maintenant: datetime) -> int` ;
  `preparer(records: list[dict], depart: int, debut: datetime, maintenant: datetime) -> list[dict]` (pointages `{seq, user_id, time, verify, state}` + `after`/`before` pour une heure non plausible, comme le relais) ;
  `empreinte(records: list[dict]) -> str` = SHA-256 hexadécimal de `json.dumps([[r["user_id"], r["time"], r["state"]] for r in records[:10]])` ;
  `point_de_depart(records, last_seq: int, reprise, maintenant, full_resend: bool) -> int` (renvoi complet ou `last_seq` nul ou `last_seq > len(records)` → `premier_a_envoyer(...)`, sinon `last_seq + 1`) ;
  `construire_envois(serial: str, device_time: str, records: list[dict], users: list[dict], punches: list[dict], last_seq: int) -> list[dict]` (corps `/sync` : lots de 500, `last_seq` = seq du dernier pointage du lot, le dernier lot porte `users` et `last_seq = len(records)`, `record_count = len(records)` partout ; aucun pointage → un seul corps avec `punches: []`).

- [ ] **Step 1 : tests**

```python
def test_first_sync_starts_at_import_date(): ...
def test_resume_after_last_seq(): ...                    # last_seq 7 sur 10 → depart 8
def test_memory_shrank_restarts(): ...                   # last_seq 12 > 10 pointages → premier_a_envoyer
def test_full_resend_when_fingerprint_changed(): ...
def test_bad_clock_gets_after_and_before(): ...          # pointage en 2032 entre deux pointages justes
def test_lots_of_500_users_in_last(): ...                # 1 201 pointages → 3 corps (500, 500, 201) ; users dans le 3e seulement ; last_seq 500, 1000, 1201
def test_no_punch_still_one_body(): ...
def test_empreinte_stable_and_sensitive(): ...           # même entrée → même empreinte ; 1er pointage changé → différente
```

- [ ] **Step 2 : lancer** — attendu : ÉCHEC.
- [ ] **Step 3 : implémenter.**
- [ ] **Step 4 : relancer** — attendu : vert.
- [ ] **Step 5 : commit** `feat(agent): logique d'envoi des pointages à Odoo`.

### Task 9 : client Odoo et lancement du programme de lecture

**Files :**
- Create : `agent/truesight_agent/pointeuse/odoo.py`, `agent/truesight_agent/pointeuse/lecteur.py`
- Test : `agent/tests/test_pointeuse_odoo.py`, `agent/tests/test_pointeuse_lecteur.py`

**Interfaces :**
- Produces (`odoo.py`) : `class OdooErreur(Exception)` avec `.kind` ∈ `"odoo_injoignable"`, `"odoo_refuse"` ; `class OdooPointeuse(url: str, token: str, timeout: float = 60, session=None)` avec `hello() -> dict` et `sync(body: dict) -> dict`. Chemin `url + "/pointage/pointeuse/api/v1"`, en-têtes `Authorization: Bearer <token>` et `User-Agent: TrueSight-Pointeuse/<__version__>`, vérification TLS active ; adresse qui ne commence pas par `https://` → `OdooErreur("odoo_refuse")` avant tout appel. Classement : 401, 404, 409 (`wrong_device`, `bad_request`, `too_many`, ou tout autre refus) → `odoo_refuse` (message = `message` du JSON d'Odoo) ; délai, nom introuvable, connexion refusée, 5xx, JSON illisible → `odoo_injoignable`. Le jeton n'apparaît dans aucun message d'exception.
- Produces (`lecteur.py`) : `class LecteurErreur(Exception)` avec `.kind` ; `helper_command() -> list[str]` (figé : `[<dossier de sys.executable>\pointeuse\truesight-pointeuse.exe]` ; sinon `[sys.executable, "-m", "truesight_pointeuse"]`) ; `lire(request: dict, timeout_s: float, run=subprocess.run) -> dict` : `run(cmd, input=json.dumps(request), capture_output=True, text=True, encoding="utf-8", timeout=timeout_s, creationflags=CREATE_NO_WINDOW sous Windows)` ; renvoie le JSON du programme tel quel (y compris `ok: false`) ; délai dépassé, programme absent, code ≠ 0 ou JSON illisible → `LecteurErreur("pointeuse_erreur", …)`.

- [ ] **Step 1 : tests**

```python
def test_hello_and_sync_send_bearer_and_parse(): ...      # fausse session qui enregistre url/en-têtes
def test_odoo_error_classification(): ...                 # 401, 404, 409 → refuse ; 502, Timeout, ConnectionError → injoignable
def test_http_url_refused_without_call(): ...
def test_token_absent_from_exception_text(): ...
def test_lire_passes_request_on_stdin_not_argv(): ...      # faux run : la Comm Key est dans input, pas dans cmd
def test_lire_timeout_and_bad_json(): ...
def test_lire_big_output_through_real_subprocess(tmp_path):   # Review Focus 2
    # petit script Python qui imprime 100 000 pointages en JSON ; lire(...) via run réel
    assert len(out["records"]) == 100_000
```

- [ ] **Step 2 : lancer** — attendu : ÉCHEC.
- [ ] **Step 3 : implémenter.**
- [ ] **Step 4 : relancer** — attendu : vert.
- [ ] **Step 5 : commit** `feat(agent): client Odoo des pointeuses et lancement du programme de lecture`.

### Task 10 : exécution des tâches dans l'agent 1.6.0

**Files :**
- Create : `agent/truesight_agent/pointeuse/tache.py`, `agent/truesight_agent/pointeuse/worker.py`
- Modify : `agent/truesight_agent/client.py` (`report_pointeuse_job`), `agent/truesight_agent/collectors.py` (`collect_local_ipv4`), `agent/truesight_agent/runner.py` (battement + 4e boucle), `agent/truesight_agent/updater.py` (arrêt de `truesight-pointeuse.exe`), `agent/installer/truesight.iss` (`StopExistingAgent` : arrêter aussi `Get-Process truesight-pointeuse`, comme `truesight-agent`), `agent/installer/preuninstall.ps1` (idem ; fichiers lancés par `-File` : rester en ASCII pur), `agent/truesight_agent/__init__.py` (`__version__ = "1.6.0"`, la ligne seulement)
- Test : `agent/tests/test_pointeuse_tache.py`, `agent/tests/test_pointeuse_worker.py`

**Interfaces :**
- Consumes : tâches 8 et 9.
- Produces : `executer(job: dict, now=lambda: datetime.now(timezone.utc), lire=lecteur.lire, odoo_factory=OdooPointeuse, monotonic=time.monotonic) -> dict` — renvoie le corps de compte rendu de la spec § 6.4 (`{ok, error_kind, message, serial, device_name, firmware, record_count, user_count, record_capacity, fingerprint, full_resend, sent, created, already, anomalies, bad_clock, clock_offset_s, clock_set, duration_s}`).
  - `sync` : `hello()` → `lire()` en mode `lecture` (avec `target_device_time` d'Odoo, `set_clock`, `clock_threshold_s`, `timeout_s = 10`, délai du sous-processus = temps restant avant `deadline - 30 s`) → `empreinte` → `full_resend` si `previous_fingerprint` et empreinte différente, ou `previous_record_count` et `record_count` plus petit → `point_de_depart` / `preparer` / `construire_envois` → `sync()` par lot en sommant `created`, `already`, `anomalies`, `bad_clock`, `sent` = nombre de pointages envoyés. Plus de temps avant un lot (`deadline - 30 s` atteint) → arrêt, `pointeuse_erreur` « délai ».
  - `test` : `lire()` en mode `identification`, sans Odoo.
  - Le compte rendu ne contient ni jeton, ni Comm Key, ni nom, ni pointage.
- Produces : `class PointeuseWorker(client, executer=tache.executer, now=lambda: datetime.now(timezone.utc))` (`deadline` de la tâche lue comme une date UTC avec fuseau) avec `submit(jobs: list[dict]) -> None` (ignore un `job_id` déjà reçu) et `run(stop_event: threading.Event) -> None` (une tâche à la fois ; si `deadline - 30 s` est déjà passé au moment de la prendre → compte rendu `pointeuse_erreur` « délai » sans lancer la lecture ; envoi du compte rendu par `client.report_pointeuse_job`, jamais d'exception qui remonte).
- Produces : `ApiClient.report_pointeuse_job(job_id: str, report: dict) -> ApiResult` (`POST /agents/{agent_id}/pointeuse-jobs/{job_id}`) ; `collectors.collect_local_ipv4() -> list[str]` (psutil `net_if_addrs`, IPv4 hors 127.0.0.0/8 et 169.254.0.0/16, `"adresse/préfixe"` calculé du masque, trié).
- `runner.py` : `meta["local_ipv4"] = collectors.collect_local_ipv4()` recalculé à chaque battement ; après `_maybe_apply_update`, `self._pointeuse_worker.submit(result.data.get("pointeuse_jobs") or [])` ; boucle `("truesight-pointeuse", …)` ajoutée à la liste `loops` de `run()`.
- `updater.py` : le script de bascule arrête aussi `taskkill.exe /F /T /IM "truesight-pointeuse.exe"` avant la copie.

- [ ] **Step 1 : tests**

```python
def test_sync_job_happy_path(): ...          # faux lire + faux Odoo : 3 nouveaux pointages envoyés, last_seq repris
def test_report_never_contains_secrets_or_names(): ...
def test_full_resend_on_fingerprint_change(): ...
def test_odoo_unreachable_reported(): ...    # error_kind "odoo_injoignable", lire jamais appelé
def test_lecteur_error_reported(): ...       # pointeuse_injoignable remonté tel quel
def test_test_job_identification_only(): ... # aucun appel Odoo
def test_deadline_reached_between_lots(): ...
def test_worker_skips_duplicate_job_ids(): ...
def test_worker_expired_job_reported_without_reading(): ...   # Review Focus 5
def test_collect_local_ipv4_format(monkeypatch): ...          # faux net_if_addrs → ["10.216.1.129/24"]
def test_update_script_stops_pointeuse_helper(): ...          # Review Focus 1 : "truesight-pointeuse.exe" dans le script de bascule
```

- [ ] **Step 2 : lancer** — attendu : ÉCHEC.
- [ ] **Step 3 : implémenter.**
- [ ] **Step 4 : relancer toute la suite agent** — attendu : vert.
- [ ] **Step 5 : commit** `feat(agent): pointeuses confiées par le serveur, IP locales (1.6.0)`.

### Task 11 : construction du paquet et essai sur la pointeuse de Tana

**Files :**
- Modify : `agent/build.ps1`, `agent/build-installer.ps1` (seulement si elle recopie des fichiers par nom)

**Interfaces :**
- Produces (paquet) : `dist\truesight-agent\pointeuse\truesight-pointeuse.exe` (+ son `_internal\`) et `dist\truesight-agent\pointeuse\truesight-pointeuse-source.zip` (contient `truesight_pointeuse\`, `run_pointeuse.py`, le dossier `zk\` de pyzk 0.9 tel qu'installé, `COPYING`) dans le zip `truesight-agent-1.6.0.zip`.
- `build.ps1`, après la construction de l'agent : second `python -m PyInstaller --onedir --name "truesight-pointeuse" --console --noconfirm --paths "$scriptDir" --collect-submodules "zk" "$scriptDir\run_pointeuse.py"` ; vérifier `dist\truesight-pointeuse\truesight-pointeuse.exe` ; le signer comme l'agent (même `sign.ps1`, mêmes paramètres) ; copier `dist\truesight-pointeuse\*` dans `dist\truesight-agent\pointeuse\` ; créer le zip des sources ; seulement ensuite `version.txt` et le zip du paquet.

- [ ] **Step 1 : construire** — `cd agent; .\build.ps1 -CertThumbprint 2D410733502EA91A104A5505D4378F43EB583A3D` (venv `agent\.venv` activé). Attendu : « Build réussi », `dist\truesight-agent-1.6.0.zip`, empreinte SHA-256 affichée.
- [ ] **Step 2 : vérifier le contenu** — `Expand-Archive` du zip dans le scratchpad : `truesight-agent\pointeuse\truesight-pointeuse.exe` et `truesight-pointeuse-source.zip` présents ; `Get-AuthenticodeSignature` des deux exe = signés.
- [ ] **Step 3 : essai en lecture seule sur la X628-C de Tana** (joignable depuis le PC de Haja) — `'{"ip":"192.168.88.131","port":4370,"comm_key":0,"timeout_s":10,"mode":"identification","target_device_time":null,"set_clock":false,"clock_threshold_s":60}' | dist\truesight-agent\pointeuse\truesight-pointeuse.exe`. Attendu : `ok: true`, série `CAD8213860002`, `record_count` ≈ 70 500 et plus, `record_capacity` 100 000, ni `users` ni `records`. Puis le même en mode `lecture` (sortie redirigée dans le scratchpad, jamais affichée ni commitée : noms des salariés) : même nombre de pointages que `record_count`, ordre croissant des `seq`, et comparaison des 10 derniers pointages avec `relais_pointeuse.py test` lancé dans le venv du relais. `set_clock` reste à `false` : rien n'est écrit sur la pointeuse.
- [ ] **Step 4 : commit** `build(agent): programme de lecture des pointeuses dans le paquet 1.6.0`.

### Task 12 : mise en service (staging Odoo, Sahloul)

Opérations, sans code. Les étapes marquées **Haja** sont les siennes.

- [ ] **Step 1 : pousser** `main` sur GitHub (HTTPS).
- [ ] **Step 2 : déployer le serveur** (fiche `project_truesight_vps_access`), sur `root@srv1867777.hstgr.cloud`, dans `/opt/truesight`, dans cet ordre :
  1. `bash ./deploy/backup.sh` (sauvegarde réussie) ; `docker compose config --services` doit lister `traefik` ;
  2. `git pull --ff-only` puis `docker compose -f docker-compose.standalone.yml build web` (l'image contient maintenant `cryptography`) ;
  3. générer la clé AVEC la nouvelle image et l'ajouter au `.env` sans l'afficher : `printf 'POINTEUSES_KEY=%s\n' "$(docker compose -f docker-compose.standalone.yml run --rm --no-deps web python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" >> .env` ; contrôler seulement `grep -c '^POINTEUSES_KEY=' .env` = 1 ;
  4. `docker compose -f docker-compose.standalone.yml up -d --no-deps web`.
  Attendu : `/healthz` OK, colonne `agents.local_ipv4` et tables `pointeuses*` présentes, aucune pointeuse, aucun changement pour le parc. La clé part dans la sauvegarde du `.env` faite par `backup.sh` dès la nuit suivante.
- [ ] **Step 3 (Haja) : téléverser `truesight-agent-1.6.0.zip`** dans Réglages › Déploiement. Attendu sous une heure : les postes de Sahloul en 1.6.0, `local_ipv4` remplies (contrôle en SQL lecture seule).
- [ ] **Step 4 (Haja, staging Odoo `https://mcm-call-support-stage-41290489.dev.odoo.com`)** : site Tunisie actif, fuseau `Africa/Tunis` ; fiches « Pointeuse Sahloul 1 » et « Sahloul 2 » (fuseau de l'horloge selon la réponse du site, date de reprise) ; « Nouveau jeton du relais » sur chacune.
- [ ] **Step 5 (Haja, TrueSight)** : créer les deux pointeuses (emplacement Tunisie, `10.216.1.21` / `10.216.1.49`, adresse du staging, jeton), **inactives** ; « Tester la lecture » sur chacune. Attendu : modèle, firmware, nombres ; si « Bloquée : réglage » (Comm Key), la saisir.
- [ ] **Step 6 : activer, puis vérifier** : première synchro réussie, pointages visibles dans Odoo (Pointage › Pointeuses), titulaire affiché.
- [ ] **Step 7 : vérifier la bascule** : mettre le titulaire en pause à la main (SQL `pointeuse_pc.pause_until`, ou attendre qu'il s'éteigne) ; attendu : un autre PC de Sahloul fait la synchro suivante.
- [ ] **Step 8 : mettre à jour** la mémoire `project_pointeuses_zkteco`, le `NOTES.md` de `mcm_pointage_zkteco` (« relais par TrueSight ») et le mode opératoire TrueSight.
