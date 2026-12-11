"""Contract tests for SecretCipher implementations."""

import pytest

from rss_distill.adapters.crypto_aesgcm import AesGcmSecretCipher, generate_master_key
from rss_distill.ports import SecretCipher
from tests.fakes import FakeSecretCipher


class SecretCipherContract:
    """Shared contract every SecretCipher implementation must satisfy."""

    @pytest.fixture
    def cipher(self) -> SecretCipher:
        raise NotImplementedError

    def test_encrypt_decrypt_and_aad_binding(self, cipher: SecretCipher) -> None:
        ct = cipher.encrypt("JBSWY3DPEHPK3PXP", aad="totp:user:42")
        assert "JBSWY3DPEHPK3PXP" not in ct
        assert cipher.decrypt(ct, aad="totp:user:42") == "JBSWY3DPEHPK3PXP"
        with pytest.raises(ValueError):
            cipher.decrypt(ct, aad="totp:user:99")

    def test_csrf_sign_and_verify(self, cipher: SecretCipher) -> None:
        tok = cipher.sign_csrf("nonce123")
        assert cipher.verify_csrf(tok) is True
        assert cipher.verify_csrf("nonce123.tampered") is False
        assert cipher.verify_csrf(".bad") is False
        assert cipher.verify_csrf("nodot") is False
        assert cipher.verify_csrf("") is False


class TestFakeSecretCipher(SecretCipherContract):
    @pytest.fixture
    def cipher(self) -> SecretCipher:
        return FakeSecretCipher()


class TestAesGcmSecretCipher(SecretCipherContract):
    @pytest.fixture
    def cipher(self) -> SecretCipher:
        return AesGcmSecretCipher(generate_master_key())
