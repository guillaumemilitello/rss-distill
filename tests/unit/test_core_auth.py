"""Unit tests for pure core auth, RFC 6238 TOTP, recovery codes, and lockout logic."""

from datetime import UTC, datetime, timedelta

import pytest

from rss_distill.core.auth import (
    build_otpauth_uri,
    compute_lockout_until,
    generate_opaque_token,
    generate_recovery_codes,
    generate_strong_password,
    generate_totp_code,
    generate_totp_secret,
    hash_recovery_code,
    hash_token,
    normalize_email,
    totp_time_step,
    validate_password_strength,
    verify_recovery_code,
    verify_totp_code,
)


def test_email_normalization_and_validation() -> None:
    assert normalize_email("  Alice@Example.COM ") == "alice@example.com"
    with pytest.raises(ValueError):
        normalize_email("not-an-email")
    with pytest.raises(ValueError):
        normalize_email("")


def test_password_strength_and_bootstrap_generator() -> None:
    assert validate_password_strength("short") is not None
    assert validate_password_strength("   ") is not None
    assert validate_password_strength("valid-strong-password-123") is None
    pw = generate_strong_password()
    assert len(pw) == 24
    assert validate_password_strength(pw) is None


def test_rfc6238_totp_generation_drift_and_replay_protection() -> None:
    # RFC 6238 SHA-1 test vector secret ("12345678901234567890" in Base32)
    rfc_secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # noqa: S105
    t59 = datetime.fromtimestamp(59, tz=UTC)
    assert totp_time_step(t59) == 1
    assert generate_totp_code(rfc_secret, 1, digits=8) == "94287082"

    secret = generate_totp_secret()
    now = datetime(2026, 6, 1, 12, 0, 15, tzinfo=UTC)
    step = totp_time_step(now)
    code = generate_totp_code(secret, step)
    assert len(code) == 6
    assert code.isdigit()

    # Valid on first use
    matched = verify_totp_code(secret, code, now)
    assert matched == step

    # Replay protection: same step rejected once recorded
    assert verify_totp_code(secret, code, now, last_used_step=matched) is None

    # ±1 step drift tolerance works (e.g. previous 30s window if not already used)
    prev_code = generate_totp_code(secret, step - 1)
    assert verify_totp_code(secret, prev_code, now) == step - 1
    assert verify_totp_code(secret, "000000", now) is None or code == "000000"
    assert verify_totp_code(secret, "abcdef", now) is None

    uri = build_otpauth_uri(secret, "user@example.com", issuer="RSS Distill")
    assert uri.startswith("otpauth://totp/RSS%20Distill:user%40example.com?")
    assert f"secret={secret}" in uri


def test_recovery_codes_and_opaque_tokens() -> None:
    codes = generate_recovery_codes(10)
    assert len(codes) == 10
    assert len(set(codes)) == 10
    hashed = hash_recovery_code(codes[0])
    assert verify_recovery_code(codes[0], hashed) is True
    assert verify_recovery_code(codes[0].replace("-", "").lower(), hashed) is True
    assert verify_recovery_code("WRONG-CODE-0000", hashed) is False

    t1 = generate_opaque_token()
    t2 = generate_opaque_token()
    assert t1 != t2
    assert len(hash_token(t1)) == 64


def test_progressive_lockout_schedule() -> None:
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    assert compute_lockout_until(4, now) is None
    assert compute_lockout_until(5, now) == now + timedelta(minutes=1)
    assert compute_lockout_until(6, now) == now + timedelta(minutes=5)
    assert compute_lockout_until(7, now) == now + timedelta(minutes=15)
    assert compute_lockout_until(8, now) == now + timedelta(minutes=30)
