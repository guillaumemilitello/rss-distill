"""Pure authentication, RFC 6238 TOTP, recovery-code, and lockout logic."""

import base64
import hashlib
import hmac
import re
import secrets
import struct
from datetime import datetime, timedelta
from urllib.parse import quote

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_BOOTSTRAP_ALPHABET = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%^&*-_"
_MIN_PASSWORD_LEN = 12
_MAX_PASSWORD_LEN = 1024


def normalize_email(raw: str) -> str:
    """Normalize and validate an email address; raises ValueError if invalid."""
    cleaned = raw.strip().lower()
    if not cleaned or len(cleaned) > 254 or not _EMAIL_RE.fullmatch(cleaned):
        raise ValueError("Please enter a valid email address.")
    return cleaned


def validate_password_strength(password: str) -> str | None:
    """Return an error message if password violates policy, else None."""
    if not password or not password.strip():
        return "Password cannot be empty."
    if len(password) < _MIN_PASSWORD_LEN:
        return f"Password must be at least {_MIN_PASSWORD_LEN} characters long."
    if len(password) > _MAX_PASSWORD_LEN:
        return f"Password must be at most {_MAX_PASSWORD_LEN} characters long."
    return None


def generate_strong_password(length: int = 24) -> str:
    """Generate a cryptographically random strong password for initial bootstrap."""
    return "".join(secrets.choice(_BOOTSTRAP_ALPHABET) for _ in range(length))


def generate_opaque_token() -> str:
    """Generate a 256-bit URL-safe random token."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Return the SHA-256 hex digest of an opaque token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_totp_secret() -> str:
    """Generate a 160-bit Base32 TOTP secret without padding."""
    raw = secrets.token_bytes(20)
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def _decode_base32_secret(secret: str) -> bytes:
    cleaned = secret.strip().replace(" ", "").upper()
    pad_len = (-len(cleaned)) % 8
    return base64.b32decode(cleaned + ("=" * pad_len), casefold=True)


def totp_time_step(now: datetime, period: int = 30) -> int:
    """Return the RFC 6238 integer time counter for a UTC timestamp."""
    return int(now.timestamp()) // period


def generate_totp_code(secret: str, step: int, digits: int = 6) -> str:
    """Compute the RFC 6238 HMAC-SHA1 TOTP code for a given time step."""
    key = _decode_base32_secret(secret)
    msg = struct.pack(">Q", step)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return f"{code_int:0{digits}d}"


def verify_totp_code(
    secret: str,
    code: str,
    now: datetime,
    *,
    last_used_step: int | None = None,
    valid_window: int = 1,
    period: int = 30,
    digits: int = 6,
) -> int | None:
    """Verify a 6-digit TOTP code with drift tolerance and replay protection.

    Returns the matched time step if valid and strictly greater than ``last_used_step``,
    otherwise returns ``None``.
    """
    cleaned = code.strip().replace(" ", "").replace("-", "")
    if len(cleaned) != digits or not cleaned.isdigit():
        return None
    try:
        _decode_base32_secret(secret)
    except Exception:
        return None

    current_step = totp_time_step(now, period=period)
    for delta in range(-valid_window, valid_window + 1):
        candidate_step = current_step + delta
        if candidate_step < 0:
            continue
        if last_used_step is not None and candidate_step <= last_used_step:
            continue
        expected = generate_totp_code(secret, candidate_step, digits=digits)
        if hmac.compare_digest(cleaned, expected):
            return candidate_step
    return None


def build_otpauth_uri(secret: str, email: str, issuer: str = "RSS Distill") -> str:
    """Build a standard otpauth:// URI for authenticator app QR codes."""
    label = f"{quote(issuer)}:{quote(email)}"
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30"


def generate_recovery_codes(count: int = 10) -> list[str]:
    """Generate human-readable one-time recovery codes (XXXX-XXXX-XXXX)."""
    codes: list[str] = []
    for _ in range(count):
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(12))
        codes.append(f"{raw[0:4]}-{raw[4:8]}-{raw[8:12]}")
    return codes


def _normalize_recovery_code(code: str) -> str:
    return code.strip().replace("-", "").replace(" ", "").upper()


def hash_recovery_code(code: str) -> str:
    """Salted SHA-256 hash of a normalized recovery code."""
    salt = secrets.token_hex(16)
    normalized = _normalize_recovery_code(code)
    digest = hashlib.sha256(f"{salt}:{normalized}".encode()).hexdigest()
    return f"{salt}:{digest}"


def verify_recovery_code(code: str, stored_hash: str) -> bool:
    """Constant-time verification of a recovery code against a stored salt:digest."""
    if ":" not in stored_hash:
        return False
    salt, expected = stored_hash.split(":", 1)
    normalized = _normalize_recovery_code(code)
    if not normalized:
        return False
    actual = hashlib.sha256(f"{salt}:{normalized}".encode()).hexdigest()
    return hmac.compare_digest(actual, expected)


def compute_lockout_until(failed_attempts: int, now: datetime) -> datetime | None:
    """Progressive brute-force lockout duration based on consecutive failures."""
    if failed_attempts < 5:
        return None
    if failed_attempts == 5:
        return now + timedelta(minutes=1)
    if failed_attempts == 6:
        return now + timedelta(minutes=5)
    if failed_attempts == 7:
        return now + timedelta(minutes=15)
    return now + timedelta(minutes=30)
