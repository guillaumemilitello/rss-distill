"""CLI handlers for `rss-distill auth ...` user, 2FA, invite, and session management."""

from __future__ import annotations

import argparse
import getpass
import sys
from datetime import timedelta

from rss_distill.adapters.auth_argon2 import Argon2PasswordHasher
from rss_distill.adapters.crypto_aesgcm import AesGcmSecretCipher, generate_master_key
from rss_distill.container import AppContainer
from rss_distill.core.auth import (
    build_otpauth_uri,
    generate_opaque_token,
    generate_recovery_codes,
    generate_totp_secret,
    hash_recovery_code,
    hash_token,
    normalize_email,
    validate_password_strength,
    verify_totp_code,
)
from rss_distill.domain import UserRole
from rss_distill.web_security import ensure_default_admin, render_qr_terminal


def register_auth_subparser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], common: argparse.ArgumentParser
) -> None:
    """Register the `auth` command group on the CLI parser."""
    _ = common
    auth_p = sub.add_parser("auth", help="Manage users, passwords, 2FA, and sessions")
    auth_sub = auth_p.add_subparsers(dest="auth_command", required=True)

    auth_sub.add_parser("generate-key", help="Generate a 256-bit RSS_DISTILL_MASTER_KEY for .env")

    setup_p = auth_sub.add_parser("setup", help="Create or update the primary admin account")
    setup_p.add_argument("--email", default=None, help="Admin email address")
    setup_p.add_argument("--password", default=None, help="Admin password (min 12 chars)")
    setup_p.add_argument("--enable-totp", action="store_true", help="Enroll 2FA TOTP")

    inv_p = auth_sub.add_parser("create-invite", help="Create a 24h one-time invite link")
    inv_p.add_argument("--email", required=True, help="Invited user email")
    inv_p.add_argument("--role", choices=["user", "admin"], default="user")

    rp_p = auth_sub.add_parser("reset-password", help="Reset a user's password and revoke sessions")
    rp_p.add_argument("--email", required=True, help="Target user email")
    rp_p.add_argument("--password", default=None, help="New password (min 12 chars)")

    rt_p = auth_sub.add_parser("reset-totp", help="Disable 2FA TOTP for a user (recovery)")
    rt_p.add_argument("--email", required=True, help="Target user email")

    rpk_p = auth_sub.add_parser("reset-passkeys", help="Remove all passkeys for a user (recovery)")
    rpk_p.add_argument("--email", required=True, help="Target user email")

    rs_p = auth_sub.add_parser("revoke-sessions", help="Revoke active sessions")
    rs_p.add_argument("--email", default=None, help="Target user email (default: all users)")

    auth_sub.add_parser("list-users", help="List all accounts and 2FA/active status")


def _prompt_password(explicit: str | None) -> str:
    if explicit is not None:
        return explicit
    pw1 = getpass.getpass("Password (min 12 chars): ")
    pw2 = getpass.getpass("Confirm password: ")
    if pw1 != pw2:
        raise ValueError("Passwords do not match.")
    return pw1


def run_auth_command(args: argparse.Namespace, container: AppContainer) -> int:
    """Execute an `rss-distill auth <subcommand>` action."""
    cmd: str = args.auth_command
    if cmd == "generate-key":
        sys.stdout.write(f"RSS_DISTILL_MASTER_KEY={generate_master_key()}\n")
        return 0

    hasher = container.password_hasher or Argon2PasswordHasher()
    repo = container.repository
    now = container.clock.now()

    if cmd == "setup":
        primary, _ = ensure_default_admin(repo, hasher, container.clock)
        raw_email = args.email or input(f"Admin email [{primary.email}]: ").strip() or primary.email
        email = normalize_email(raw_email)
        password = _prompt_password(args.password)
        err = validate_password_strength(password)
        if err is not None:
            sys.stderr.write(f"Error: {err}\n")
            return 2
        with repo.transaction():
            user = repo.update_auth_user_credentials(
                primary.id,
                email=email,
                password_hash=hasher.hash(password),
                must_change_password=False,
                updated_at=now,
            )
            repo.delete_all_sessions(user.id)
        sys.stdout.write(f"Admin account updated: {user.email}\n")

        if args.enable_totp:
            cipher = container.secret_cipher or AesGcmSecretCipher()
            secret = generate_totp_secret()
            uri = build_otpauth_uri(secret, user.email, issuer=container.config.auth.totp_issuer)
            sys.stdout.write("\nScan this QR code with your authenticator app:\n")
            sys.stdout.write(render_qr_terminal(uri))
            sys.stdout.write(f"Manual setup key: {secret}\n")
            code = input("Enter 6-digit code from your authenticator to confirm: ").strip()
            step = verify_totp_code(secret, code, container.clock.now())
            if step is None:
                sys.stderr.write("Error: Invalid TOTP code; 2FA was NOT enabled.\n")
                return 2
            codes = generate_recovery_codes()
            with repo.transaction():
                repo.update_auth_user_totp(
                    user.id,
                    totp_secret_enc=cipher.encrypt(secret, aad=f"totp:user:{user.id}"),
                    totp_enabled=True,
                    last_totp_step=step,
                    updated_at=container.clock.now(),
                )
                repo.replace_recovery_codes(user.id, [hash_recovery_code(c) for c in codes])
            sys.stdout.write("2FA enabled. Save these one-time recovery codes:\n")
            for c in codes:
                sys.stdout.write(f"  {c}\n")
        return 0

    if cmd == "create-invite":
        email = normalize_email(args.email)
        if repo.get_auth_user_by_email(email) is not None:
            sys.stderr.write(f"Error: User '{email}' already exists.\n")
            return 2
        role: UserRole = "admin" if args.role == "admin" else "user"
        raw_token = generate_opaque_token()
        with repo.transaction():
            repo.create_invite(
                token_hash=hash_token(raw_token),
                email=email,
                role=role,
                created_by_user_id=None,
                created_at=now,
                expires_at=now + timedelta(hours=container.config.auth.invite_ttl_hours),
            )
        sys.stdout.write(f"Invite path (valid {container.config.auth.invite_ttl_hours}h):\n")
        sys.stdout.write(f"  /invite/{raw_token}\n")
        return 0

    if cmd == "reset-password":
        email = normalize_email(args.email)
        target = repo.get_auth_user_by_email(email)
        if target is None:
            sys.stderr.write(f"Error: User '{email}' not found.\n")
            return 1
        password = _prompt_password(args.password)
        err = validate_password_strength(password)
        if err is not None:
            sys.stderr.write(f"Error: {err}\n")
            return 2
        with repo.transaction():
            repo.update_auth_user_credentials(
                target.id,
                password_hash=hasher.hash(password),
                must_change_password=False,
                updated_at=now,
            )
            repo.reset_auth_failures(target.id, now)
            revoked = repo.delete_all_sessions(target.id)
        sys.stdout.write(f"Password reset for {email}; revoked {revoked} session(s).\n")
        return 0

    if cmd == "reset-totp":
        email = normalize_email(args.email)
        target = repo.get_auth_user_by_email(email)
        if target is None:
            sys.stderr.write(f"Error: User '{email}' not found.\n")
            return 1
        with repo.transaction():
            repo.update_auth_user_totp(
                target.id,
                totp_secret_enc=None,
                totp_enabled=False,
                last_totp_step=None,
                updated_at=now,
            )
            repo.replace_recovery_codes(target.id, [])
        sys.stdout.write(f"2FA disabled for {email}.\n")
        return 0

    if cmd == "reset-passkeys":
        email = normalize_email(args.email)
        target = repo.get_auth_user_by_email(email)
        if target is None:
            sys.stderr.write(f"Error: User '{email}' not found.\n")
            return 1
        with repo.transaction():
            removed = repo.delete_all_passkeys(target.id)
        sys.stdout.write(f"Removed {removed} passkey(s) for {email}.\n")
        return 0

    if cmd == "revoke-sessions":
        target_uid: int | None = None
        if args.email:
            email = normalize_email(args.email)
            target = repo.get_auth_user_by_email(email)
            if target is None:
                sys.stderr.write(f"Error: User '{email}' not found.\n")
                return 1
            target_uid = target.id
        with repo.transaction():
            revoked = repo.delete_all_sessions(target_uid)
        sys.stdout.write(f"Revoked {revoked} session(s).\n")
        return 0

    if cmd == "list-users":
        users = repo.list_auth_users()
        if not users:
            sys.stdout.write("No users yet (bootstrap admin is created on first web start).\n")
            return 0
        for u in users:
            pk_count = repo.count_passkeys(u.id)
            sys.stdout.write(
                f"{u.id}: {u.email} role={u.role} active={u.is_active} "
                f"totp={u.totp_enabled} passkeys={pk_count}\n"
            )
        return 0

    return 1
