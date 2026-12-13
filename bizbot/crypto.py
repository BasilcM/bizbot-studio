"""API keys and channel tokens are encrypted at rest and never sent back to the browser."""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken


class Vault:
    def __init__(self, secret: str):
        key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
        self.f = Fernet(key)

    def seal(self, value: str) -> str:
        return self.f.encrypt(value.encode()).decode()

    def open(self, token: str) -> str | None:
        try:
            return self.f.decrypt(token.encode()).decode()
        except InvalidToken:
            return None


def mask(value: str) -> str:
    return value[:3] + "…" + value[-4:] if len(value) > 10 else "••••"
