"""Chiffrement des secrets des pointeuses (jeton Odoo, Comm Key).

Fernet, clé ``POINTEUSES_KEY`` (urlsafe base64, 32 octets). Sans clé, rien ne
s'écrit ni ne se lit : ``SecretKeyMissing``. Les secrets ne sont jamais journalisés.
"""
from cryptography.fernet import Fernet, InvalidToken
from flask import current_app


class SecretKeyMissing(RuntimeError):
    """La clé de chiffrement des pointeuses est absente ou invalide."""


def _fernet() -> Fernet:
    key = (current_app.config.get("POINTEUSES_KEY") or "").strip()
    if not key:
        raise SecretKeyMissing("POINTEUSES_KEY n'est pas définie")
    try:
        return Fernet(key.encode())
    except (ValueError, TypeError) as exc:
        raise SecretKeyMissing("POINTEUSES_KEY est invalide") from exc


def secrets_available() -> bool:
    """Vrai si une clé utilisable est configurée."""
    try:
        _fernet()
    except SecretKeyMissing:
        return False
    return True


def encrypt_secret(plain: str) -> str:
    return _fernet().encrypt(plain.encode("utf-8")).decode("ascii")


def decrypt_secret(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise SecretKeyMissing("secret illisible avec la clé actuelle") from exc
