"""Contract tests for PasswordHasher implementations."""

import pytest

from rss_distill.adapters.auth_argon2 import Argon2PasswordHasher
from rss_distill.ports import PasswordHasher
from tests.fakes import FakePasswordHasher


class PasswordHasherContract:
    """Shared contract every PasswordHasher implementation must satisfy."""

    @pytest.fixture
    def hasher(self) -> PasswordHasher:
        raise NotImplementedError

    def test_hash_and_verify_roundtrip(self, hasher: PasswordHasher) -> None:
        hashed = hasher.hash("correct-horse-battery-staple")
        assert hashed != "correct-horse-battery-staple"
        assert hasher.verify("correct-horse-battery-staple", hashed) is True
        assert hasher.verify("wrong-password", hashed) is False
        assert hasher.verify("anything", "") is False
        assert isinstance(hasher.needs_rehash(hashed), bool)
        assert hasher.needs_rehash("invalid-hash-format") is True


class TestFakePasswordHasher(PasswordHasherContract):
    @pytest.fixture
    def hasher(self) -> PasswordHasher:
        return FakePasswordHasher()


class TestArgon2PasswordHasher(PasswordHasherContract):
    @pytest.fixture
    def hasher(self) -> PasswordHasher:
        return Argon2PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1)
