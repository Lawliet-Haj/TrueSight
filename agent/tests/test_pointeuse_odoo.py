import pytest
import requests

from truesight_agent import __version__
from truesight_agent.pointeuse.odoo import OdooErreur, OdooPointeuse

TOKEN = "jeton-secret-123"


class Rep:
    def __init__(self, status=200, data=None, bad_json=False):
        self.status_code = status
        self._data = data
        self._bad = bad_json

    def json(self):
        if self._bad:
            raise ValueError("pas du json")
        return self._data


class Session:
    def __init__(self, reponse=None, erreur=None):
        self.reponse, self.erreur, self.appels = reponse, erreur, []

    def request(self, method, url, **kw):
        self.appels.append((method, url, kw))
        if self.erreur:
            raise self.erreur
        return self.reponse


def client(session):
    return OdooPointeuse("https://odoo.exemple.fr", TOKEN, session=session)


def test_hello_and_sync_send_bearer_and_parse():
    s = Session(Rep(200, {"ok": True}))
    c = client(s)
    assert c.hello() == {"ok": True}
    assert c.sync({"a": 1}) == {"ok": True}
    (m1, u1, k1), (m2, u2, k2) = s.appels
    assert (m1, u1) == ("GET", "https://odoo.exemple.fr/pointage/pointeuse/api/v1/hello")
    assert (m2, u2) == ("POST", "https://odoo.exemple.fr/pointage/pointeuse/api/v1/sync")
    assert k2["json"] == {"a": 1}
    assert k1["headers"]["Authorization"] == "Bearer " + TOKEN
    assert k1["headers"]["User-Agent"] == "TrueSight-Pointeuse/" + __version__
    assert k1.get("verify", True) is True


def test_per_call_timeout_overrides_default():
    s = Session(Rep(200, {"ok": True}))
    c = OdooPointeuse("https://odoo.exemple.fr", TOKEN, timeout=60, session=s)
    c.hello()
    c.hello(timeout=12.5)
    c.sync({"a": 1}, timeout=7)
    assert [kw["timeout"] for _, _, kw in s.appels] == [60, 12.5, 7]


@pytest.mark.parametrize("status", [401, 404, 409])
def test_refusals(status):
    s = Session(Rep(status, {"ok": False, "error": "wrong_device", "message": "Autre pointeuse"}))
    with pytest.raises(OdooErreur) as e:
        client(s).sync({})
    assert e.value.kind == "odoo_refuse"
    if status == 409:
        assert "Autre pointeuse" in str(e.value)


def test_refusal_without_json_body():
    with pytest.raises(OdooErreur) as e:
        client(Session(Rep(404, bad_json=True))).hello()
    assert e.value.kind == "odoo_refuse"


@pytest.mark.parametrize("session", [
    Session(Rep(502, {})),
    Session(erreur=requests.Timeout("x")),
    Session(erreur=requests.ConnectionError("x")),
    Session(Rep(200, bad_json=True)),
])
def test_unreachable(session):
    with pytest.raises(OdooErreur) as e:
        client(session).sync({})
    assert e.value.kind == "odoo_injoignable"


def test_http_url_refused_without_call():
    s = Session(Rep(200, {}))
    with pytest.raises(OdooErreur) as e:
        OdooPointeuse("http://odoo.exemple.fr", TOKEN, session=s).hello()
    assert e.value.kind == "odoo_refuse"
    assert s.appels == []


def test_token_absent_from_exception_text():
    cas = [Session(Rep(401, {"message": "non"})), Session(Rep(500, {})),
           Session(erreur=requests.ConnectionError("Bearer " + TOKEN)),
           Session(Rep(200, bad_json=True))]
    for s in cas:
        with pytest.raises(OdooErreur) as e:
            client(s).hello()
        assert TOKEN not in str(e.value) and TOKEN not in repr(e.value)
    assert TOKEN not in repr(client(Session()))


@pytest.mark.parametrize("status", [400, 403, 408, 413, 429])
def test_other_non_200_are_unreachable(status):
    s = Session(Rep(status, bad_json=True))
    with pytest.raises(OdooErreur) as e:
        client(s).sync({})
    assert e.value.kind == "odoo_injoignable"


def test_ssl_error_keeps_type_name_without_token():
    s = Session(erreur=requests.exceptions.SSLError("Bearer " + TOKEN))
    with pytest.raises(OdooErreur) as e:
        client(s).hello()
    assert e.value.kind == "odoo_injoignable"
    assert "SSLError" in str(e.value) and TOKEN not in str(e.value)


def test_refusal_message_has_status_and_error_code():
    s = Session(Rep(409, {"ok": False, "error": "wrong_device", "message": "Autre pointeuse"}))
    with pytest.raises(OdooErreur) as e:
        client(s).sync({})
    assert e.value.kind == "odoo_refuse"
    assert "409" in str(e.value) and "wrong_device" in str(e.value) and "Autre pointeuse" in str(e.value)


# --- m2 : une session par client (donc par tâche), fermée par close() -------------
def test_one_session_per_client_closed_once(monkeypatch):
    from truesight_agent.pointeuse import odoo as module

    creees = []

    class S(Session):
        def __init__(self):
            super().__init__(Rep(200, {"ok": True}))
            self.fermee = 0
            creees.append(self)

        def close(self):
            self.fermee += 1

    monkeypatch.setattr(module.requests, "Session", S)
    c = OdooPointeuse("https://odoo.exemple.fr", TOKEN)
    assert creees == []                     # rien avant le premier appel
    c.hello()
    c.sync({"a": 1})
    c.hello()
    assert len(creees) == 1 and len(creees[0].appels) == 3
    c.close()
    c.close()
    assert creees[0].fermee == 1


def test_close_without_call_and_injected_session_left_open(monkeypatch):
    from truesight_agent.pointeuse import odoo as module

    monkeypatch.setattr(module.requests, "Session",
                        lambda: (_ for _ in ()).throw(AssertionError("session inutile")))
    OdooPointeuse("https://odoo.exemple.fr", TOKEN).close()
    s = Session(Rep(200, {"ok": True}))
    s.fermee = 0
    s.close = lambda: setattr(s, "fermee", s.fermee + 1)
    c = client(s)
    c.hello()
    c.close()
    assert s.fermee == 0                    # la session fournie appartient à l'appelant
