"""Password hashing, opaque tokens and provider-credential encryption."""

import hashlib
import hmac
import secrets
from uuid import UUID

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.core.config import Settings

_hasher = PasswordHasher()  # Argon2id with the library's recommended parameters
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))

API_KEY_PREFIX = "relay_sk_"


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored: str | None, password: str) -> bool:
    """Always does one Argon2 verification, so unknown accounts take as long as known ones."""
    try:
        return _hasher.verify(stored or _DUMMY_HASH, password) and stored is not None
    except (VerificationError, InvalidHashError):
        return False


class Secrets:
    def __init__(self, settings: Settings) -> None:
        self._key = settings.secret_key.encode()
        self._session_key = (settings.session_secret or settings.secret_key).encode()
        self._fernet = MultiFernet(
            [Fernet(k.strip()) for k in settings.encryption_keys.split(",") if k.strip()]
        )

    def digest(self, purpose: str, value: str) -> str:
        """Keyed one-way digest. Inputs are 256-bit random tokens, so a fast MAC is enough."""
        return self._mac(self._key if purpose == "api_key" else self._session_key, purpose, value)

    def accepted(self, purpose: str, value: str) -> list[str]:
        """Digests to look a token up by. The second is the form used before session digests
        had a key of their own, so an upgrade signs nobody out."""
        return list({self.digest(purpose, value), self._mac(self._key, purpose, value)})

    @staticmethod
    def _mac(key: bytes, purpose: str, value: str) -> str:
        return hmac.new(key, f"{purpose}:{value}".encode(), hashlib.sha256).hexdigest()

    def end_user(self, team_id: UUID, value: str) -> str:
        """The gateway's name for an end user, see `labels.rs`."""
        return f"eu_{self._mac(self._key, 'end_user', f'{team_id}:{value}')[:24]}"

    def verify(self, purpose: str, value: str, expected: str) -> bool:
        return any([hmac.compare_digest(d, expected) for d in self.accepted(purpose, value)])

    def new_api_key(self) -> tuple[str, str, str]:
        """Returns (full key, lookup prefix, digest). Only the last two are stored."""
        lookup = secrets.token_hex(6)
        full = f"{API_KEY_PREFIX}{lookup}_{secrets.token_urlsafe(32)}"
        return full, lookup, self.digest("api_key", full)

    @staticmethod
    def api_key_lookup(full: str) -> str | None:
        if not full.startswith(API_KEY_PREFIX):
            return None
        lookup, sep, secret = full[len(API_KEY_PREFIX) :].partition("_")
        return lookup if sep and secret and len(lookup) == 12 else None

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str:
        try:
            return self._fernet.decrypt(value.encode()).decode()
        except InvalidToken as exc:
            raise RuntimeError("provider credential cannot be decrypted with current keys") from exc
