import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

MIN_PASSWORD_LENGTH = 10
API_TOKEN_PREFIX = "aim_"

# Small curated weak password list (design §4.7).
COMMON_WEAK_PASSWORDS = frozenset(
    {
        "1234567890",
        "0123456789",
        "password12",
        "password123",
        "password1234",
        "qwertyuiop",
        "qwerty12345",
        "letmein1234",
        "welcome1234",
        "admin123456",
        "iloveyou123",
        "changeme123",
        "aimeter1234",
    }
)

_password_hasher = PasswordHasher()


def validate_password_policy(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.")
    if password.lower() in COMMON_WEAK_PASSWORDS:
        raise ValueError("Password is too common; please choose a stronger password.")


def hash_password(password: str) -> str:
    validate_password_policy(password)
    return _password_hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    if not password_hash:
        return False
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def generate_random_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def generate_api_token() -> tuple[str, str, str]:
    """Return (plaintext, token_hash, display_prefix)."""
    plaintext = f"{API_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    token_hash = hash_token(plaintext)
    display_prefix = plaintext[:12]
    return plaintext, token_hash, display_prefix


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def compute_csrf_token(session_id_hash: str, secret_key: str) -> str:
    return hmac.new(
        secret_key.encode("utf-8"),
        session_id_hash.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


@dataclass
class _AttemptState:
    failures: int = 0
    blocked_until: datetime | None = None


class LoginRateLimiter:
    """In-memory exponential backoff limiter keyed by (ip, email).

    Design §4.7 / §12: limits by IP + email combination rather than permanently
    locking the account alone.
    """

    def __init__(self, base_seconds: int = 2, max_seconds: int = 900, free_attempts: int = 3) -> None:
        self._base_seconds = base_seconds
        self._max_seconds = max_seconds
        self._free_attempts = free_attempts
        self._attempts: dict[tuple[str, str], _AttemptState] = {}

    def _key(self, ip: str, email: str) -> tuple[str, str]:
        return (ip or "unknown", email.strip().lower())

    def check_allowed(self, ip: str, email: str, now: datetime | None = None) -> int:
        """Return 0 if allowed, otherwise retry-after seconds."""
        now = now or datetime.now(UTC)
        state = self._attempts.get(self._key(ip, email))
        if not state or not state.blocked_until:
            return 0
        if state.blocked_until <= now:
            return 0
        return max(1, int((state.blocked_until - now).total_seconds()))

    def record_failure(self, ip: str, email: str, now: datetime | None = None) -> int:
        now = now or datetime.now(UTC)
        key = self._key(ip, email)
        state = self._attempts.setdefault(key, _AttemptState())
        state.failures += 1
        if state.failures <= self._free_attempts:
            return 0
        exponent = state.failures - self._free_attempts - 1
        delay = min(self._max_seconds, self._base_seconds * (2**exponent))
        state.blocked_until = now + timedelta(seconds=delay)
        return delay

    def reset(self, ip: str, email: str) -> None:
        self._attempts.pop(self._key(ip, email), None)

    def reset_email(self, email: str) -> None:
        normalized = email.strip().lower()
        to_delete = [k for k in self._attempts if k[1] == normalized]
        for k in to_delete:
            self._attempts.pop(k, None)
