"""WebAuthn/FIDO2 passkey verifier adapter backed by py_webauthn."""

import json

import webauthn
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from rss_distill.domain import VerifiedPasskeyAuthentication, VerifiedPasskeyRegistration
from rss_distill.ports import PasskeyError


def _parse_transports(credential_json: str) -> list[str]:
    try:
        payload = json.loads(credential_json)
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []
    response = payload.get("response")
    if not isinstance(response, dict):
        return []
    raw_transports = response.get("transports")
    if not isinstance(raw_transports, list):
        return []
    return [str(t) for t in raw_transports if isinstance(t, str)]


class PyWebAuthnVerifier:
    """PasskeyVerifier implementation using the `webauthn` library."""

    def generate_registration_options(
        self,
        *,
        rp_id: str,
        rp_name: str,
        user_id: int,
        user_email: str,
        user_display_name: str,
        existing_credential_ids: list[str],
    ) -> tuple[str, str]:
        """Generate WebAuthn registration options JSON and base64url challenge."""
        exclude = [
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(cid))
            for cid in existing_credential_ids
        ]
        opts = webauthn.generate_registration_options(
            rp_id=rp_id,
            rp_name=rp_name,
            user_id=str(user_id).encode("utf-8"),
            user_name=user_email,
            user_display_name=user_display_name or user_email,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.PREFERRED,
            ),
            exclude_credentials=exclude,
        )
        return webauthn.options_to_json(opts), bytes_to_base64url(opts.challenge)

    def verify_registration(
        self,
        *,
        credential_json: str,
        expected_challenge_b64: str,
        expected_rp_id: str,
        expected_origin: str,
    ) -> VerifiedPasskeyRegistration:
        """Verify a WebAuthn registration response and return credential details."""
        try:
            verified = webauthn.verify_registration_response(
                credential=credential_json,
                expected_challenge=base64url_to_bytes(expected_challenge_b64),
                expected_rp_id=expected_rp_id,
                expected_origin=expected_origin,
                require_user_verification=False,
            )
        except (WebAuthnException, ValueError, KeyError) as exc:
            raise PasskeyError(str(exc)) from exc
        return VerifiedPasskeyRegistration(
            credential_id=bytes_to_base64url(verified.credential_id),
            public_key=verified.credential_public_key,
            sign_count=verified.sign_count,
            transports=_parse_transports(credential_json),
            aaguid=str(verified.aaguid),
        )

    def generate_authentication_options(
        self,
        *,
        rp_id: str,
        allowed_credential_ids: list[str] | None = None,
    ) -> tuple[str, str]:
        """Generate WebAuthn authentication options JSON and base64url challenge."""
        allow_credentials = (
            [
                PublicKeyCredentialDescriptor(id=base64url_to_bytes(cid))
                for cid in allowed_credential_ids
            ]
            if allowed_credential_ids
            else None
        )
        opts = webauthn.generate_authentication_options(
            rp_id=rp_id,
            allow_credentials=allow_credentials,
            user_verification=UserVerificationRequirement.PREFERRED,
        )
        return webauthn.options_to_json(opts), bytes_to_base64url(opts.challenge)

    def verify_authentication(
        self,
        *,
        credential_json: str,
        expected_challenge_b64: str,
        expected_rp_id: str,
        expected_origin: str,
        credential_public_key: bytes,
        credential_current_sign_count: int,
    ) -> VerifiedPasskeyAuthentication:
        """Verify a WebAuthn authentication assertion and return updated sign count."""
        try:
            verified = webauthn.verify_authentication_response(
                credential=credential_json,
                expected_challenge=base64url_to_bytes(expected_challenge_b64),
                expected_rp_id=expected_rp_id,
                expected_origin=expected_origin,
                credential_public_key=credential_public_key,
                credential_current_sign_count=credential_current_sign_count,
                require_user_verification=False,
            )
        except (WebAuthnException, ValueError, KeyError) as exc:
            raise PasskeyError(str(exc)) from exc
        return VerifiedPasskeyAuthentication(
            credential_id=bytes_to_base64url(verified.credential_id),
            new_sign_count=verified.new_sign_count,
        )
