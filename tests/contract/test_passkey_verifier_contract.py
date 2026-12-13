"""Contract tests for PasskeyVerifier implementations."""

import json

import pytest

from rss_distill.adapters.auth_webauthn import PyWebAuthnVerifier
from rss_distill.ports import PasskeyError, PasskeyVerifier
from tests.fakes import FakePasskeyVerifier


class PasskeyVerifierContract:
    """Shared contract every PasskeyVerifier implementation must satisfy."""

    @pytest.fixture
    def verifier(self) -> PasskeyVerifier:
        raise NotImplementedError

    def test_generate_registration_options_shape(self, verifier: PasskeyVerifier) -> None:
        options_json, challenge_b64 = verifier.generate_registration_options(
            rp_id="example.com",
            rp_name="RSS Distill",
            user_id=42,
            user_email="alice@example.com",
            user_display_name="Alice",
            existing_credential_ids=["AQID"],
        )
        assert challenge_b64
        data = json.loads(options_json)
        assert data["rp"]["id"] == "example.com"
        assert data["rp"]["name"] == "RSS Distill"
        assert data["user"]["name"] == "alice@example.com"
        assert len(data["excludeCredentials"]) == 1
        assert data["excludeCredentials"][0]["id"] == "AQID"

    def test_generate_authentication_options_shape(self, verifier: PasskeyVerifier) -> None:
        options_json, challenge_b64 = verifier.generate_authentication_options(
            rp_id="example.com",
            allowed_credential_ids=["AQID", "BAUG"],
        )
        assert challenge_b64
        data = json.loads(options_json)
        assert data["rpId"] == "example.com"
        assert [c["id"] for c in data["allowCredentials"]] == ["AQID", "BAUG"]

    def test_verify_registration_rejects_invalid_credential(
        self, verifier: PasskeyVerifier
    ) -> None:
        with pytest.raises(PasskeyError):
            verifier.verify_registration(
                credential_json="not-valid-json",
                expected_challenge_b64="AQID",
                expected_rp_id="example.com",
                expected_origin="https://example.com",
            )

    def test_verify_authentication_rejects_invalid_credential(
        self, verifier: PasskeyVerifier
    ) -> None:
        with pytest.raises(PasskeyError):
            verifier.verify_authentication(
                credential_json="{}",
                expected_challenge_b64="AQID",
                expected_rp_id="example.com",
                expected_origin="https://example.com",
                credential_public_key=b"invalid-cose-key",
                credential_current_sign_count=0,
            )


class TestFakePasskeyVerifier(PasskeyVerifierContract):
    @pytest.fixture
    def verifier(self) -> PasskeyVerifier:
        return FakePasskeyVerifier()

    def test_fake_registration_and_authentication_roundtrip(
        self, verifier: PasskeyVerifier
    ) -> None:
        _, reg_challenge = verifier.generate_registration_options(
            rp_id="example.com",
            rp_name="RSS Distill",
            user_id=1,
            user_email="alice@example.com",
            user_display_name="",
            existing_credential_ids=[],
        )
        reg = verifier.verify_registration(
            credential_json=json.dumps(
                {
                    "id": "cred-1",
                    "challenge": reg_challenge,
                    "sign_count": 1,
                    "response": {"transports": ["internal", "hybrid"]},
                    "aaguid": "00000000-0000-0000-0000-000000000000",
                }
            ),
            expected_challenge_b64=reg_challenge,
            expected_rp_id="example.com",
            expected_origin="https://example.com",
        )
        assert reg.credential_id == "cred-1"
        assert reg.transports == ["internal", "hybrid"]

        _, auth_challenge = verifier.generate_authentication_options(
            rp_id="example.com",
            allowed_credential_ids=["cred-1"],
        )
        auth = verifier.verify_authentication(
            credential_json=json.dumps(
                {
                    "id": "cred-1",
                    "challenge": auth_challenge,
                    "sign_count": 2,
                }
            ),
            expected_challenge_b64=auth_challenge,
            expected_rp_id="example.com",
            expected_origin="https://example.com",
            credential_public_key=reg.public_key,
            credential_current_sign_count=reg.sign_count,
        )
        assert auth.credential_id == "cred-1"
        assert auth.new_sign_count == 2


class TestPyWebAuthnVerifier(PasskeyVerifierContract):
    @pytest.fixture
    def verifier(self) -> PasskeyVerifier:
        return PyWebAuthnVerifier()
