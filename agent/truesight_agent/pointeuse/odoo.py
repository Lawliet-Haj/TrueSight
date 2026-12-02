"""Client HTTP de l'API des pointeuses d'Odoo (mcm_pointage_zkteco).

Le jeton ne figure dans aucun message d'exception, ni dans le repr de l'objet.
"""
import requests

from truesight_agent import __version__

CHEMIN = "/pointage/pointeuse/api/v1"


class OdooErreur(Exception):
    """kind : 'odoo_injoignable' (on réessaiera) ou 'odoo_refuse' (Odoo a dit non)."""

    def __init__(self, kind: str, message: str = ""):
        super().__init__(message or kind)
        self.kind = kind


class OdooPointeuse:
    """Un client par tâche : une seule session HTTP pour tous ses appels (connexion TLS
    réutilisée), fermée par `close()` à la fin de la tâche."""

    def __init__(self, url: str, token: str, timeout: float = 60, session=None):
        self._url = (url or "").rstrip("/")
        self._token = token
        self._timeout = timeout
        self._session = session      # fournie par l'appelant : jamais fermée ici
        self._propre = None          # créée par ce client au premier appel

    def __repr__(self):
        return "OdooPointeuse(url=%r)" % self._url

    def close(self) -> None:
        """Ferme la session créée par ce client (sans effet si aucune ou déjà fermée)."""
        propre, self._propre = self._propre, None
        if propre is not None:
            propre.close()

    def _session_http(self):
        if self._session is not None:
            return self._session
        if self._propre is None:
            self._propre = requests.Session()
        return self._propre

    def hello(self, timeout: float | None = None) -> dict:
        return self._appeler("GET", "/hello", timeout=timeout)

    def sync(self, body: dict, timeout: float | None = None) -> dict:
        return self._appeler("POST", "/sync", body, timeout=timeout)

    def _appeler(self, methode: str, chemin: str, body=None, timeout=None) -> dict:
        """`timeout` (secondes) : délai de CET appel ; sinon celui du client."""
        if not self._url.startswith("https://"):
            raise OdooErreur("odoo_refuse", "L'adresse d'Odoo doit commencer par https://")
        session = self._session_http()
        kw = {
            "headers": {"Authorization": "Bearer " + self._token,
                        "User-Agent": "TrueSight-Pointeuse/" + __version__},
            "timeout": self._timeout if timeout is None else timeout,
            "verify": True,
        }
        if body is not None:
            kw["json"] = body
        try:
            rep = session.request(methode, self._url + CHEMIN + chemin, **kw)
        except requests.Timeout:
            raise OdooErreur("odoo_injoignable", "Odoo ne répond pas (délai dépassé)") from None
        except requests.RequestException as exc:
            # Le nom du type (SSLError, ConnectionError…) sert au diagnostic ; str(exc) est exclu.
            raise OdooErreur("odoo_injoignable",
                             "Odoo est injoignable (%s)" % type(exc).__name__) from None
        statut = rep.status_code
        if statut in (401, 404, 409):
            raise OdooErreur("odoo_refuse", self._message(rep, statut))
        if statut != 200:
            raise OdooErreur("odoo_injoignable", "Odoo a répondu une erreur %s" % statut)
        try:
            data = rep.json()
        except ValueError:
            raise OdooErreur("odoo_injoignable", "Réponse d'Odoo illisible") from None
        if not isinstance(data, dict):
            raise OdooErreur("odoo_injoignable", "Réponse d'Odoo illisible")
        return data

    @staticmethod
    def _message(rep, statut: int) -> str:
        try:
            data = rep.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            data = {}
        texte = "Odoo a refusé la demande (HTTP %s" % statut
        if data.get("error"):
            texte += ", %s" % data["error"]
        texte += ")"
        if data.get("message"):
            texte += " : %s" % data["message"]
        return texte
