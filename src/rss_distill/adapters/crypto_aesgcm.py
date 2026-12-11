"""Authenticated encryption (AES-256-GCM) and HKDF key derivation adapter."""

import base64
import binascii
import hashlib
import hmac
import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MASTER_KEY_ENV = "RSS_DISTILL_MASTER_KEY"
_NONCE_BYTES = 12


def generate_master_key() -> str:
    """Generate a 256-bit URL-safe base64 master key for RSS_DISTILL_MASTER_KEY."""
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")


def decode_master_key(raw: str) -> bytes:
    """Decode and validate a base64url master key (>= 32 bytes)."""
    cleaned = raw.strip()
    if not cleaned:
        raise RuntimeError(
            f"{MASTER_KEY_ENV} is required. Generate one with: uv run rss-distill auth generate-key"
        )
    pad_len = (-len(cleaned)) % 4
    try:
        key_bytes = base64.urlsafe_b64decode(cleaned + ("=" * pad_len))
    except (binascii.Error, ValueError) as exc:
        raise RuntimeError(f"{MASTER_KEY_ENV} is not valid base64url: {exc}") from exc
    if len(key_bytes) < 32:
        raise RuntimeError(
            f"{MASTER_KEY_ENV} must decode to at least 32 bytes (256 bits). "
            "Generate one with: uv run rss-distill auth generate-key"
        )
    return key_bytes


def _derive_subkey(master_key: bytes, info: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=info,
    ).derive(master_key)


class AesGcmSecretCipher:
    """Encrypts secrets at rest with AES-256-GCM and signs CSRF tokens with HKDF subkeys."""

    def __init__(self, master_key: str | None = None) -> None:
        raw = master_key if master_key is not None else os.environ.get(MASTER_KEY_ENV, "")
        key_bytes = decode_master_key(raw)
        self._enc_key = _derive_subkey(key_bytes, b"rss-distill:totp-encryption-v1")
        self._csrf_key = _derive_subkey(key_bytes, b"rss-distill:csrf-signing-v1")
        self._aesgcm = AESGCM(self._enc_key)

    def encrypt(self, plaintext: str, *, aad: str) -> str:
        """Encrypt plaintext with a fresh 96-bit nonce and associated data."""
        nonce = secrets.token_bytes(_NONCE_BYTES)
        ct = self._aesgcm.encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8"))
        return base64.urlsafe_b64encode(nonce + ct).decode("ascii")

    def decrypt(self, ciphertext: str, *, aad: str) -> str:
        """Decrypt ciphertext and verify authenticity against associated data."""
        try:
            raw = base64.urlsafe_b64decode(ciphertext.encode("ascii"))
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Invalid ciphertext encoding") from exc
        if len(raw) <= _NONCE_BYTES:
            raise ValueError("Truncated ciphertext")
        nonce, ct = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
        try:
            pt = self._aesgcm.decrypt(nonce, ct, aad.encode("utf-8"))
        except InvalidTag as exc:
            raise ValueError("Ciphertext authentication failed") from exc
        return pt.decode("utf-8")

    def sign_csrf(self, nonce: str) -> str:
        """Return '<nonce>.<hmac_hex>' for a double-submit CSRF token."""
        sig = hmac.new(self._csrf_key, nonce.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{nonce}.{sig}"

    def verify_csrf(self, token: str) -> bool:
        """Verify an HMAC-signed CSRF token in constant time."""
        if not token or "." not in token:
            return False
        nonce, sig = token.split(".", 1)
        if not nonce or not sig:
            return False
        expected = hmac.new(self._csrf_key, nonce.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)
