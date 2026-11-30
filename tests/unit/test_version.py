"""Unit tests for commit-hash and package version helpers."""

import pytest

from rss_distill.version import get_build_info, get_git_sha


def test_get_git_sha_uses_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RSS_DISTILL_GIT_SHA", "abc1234")
    assert get_git_sha() == "abc1234"
    info = get_build_info("fetch-svc")
    assert info.service == "fetch-svc"
    assert info.git_sha == "abc1234"
    assert info.package_version


def test_get_git_sha_falls_back_to_git_or_dev(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RSS_DISTILL_GIT_SHA", raising=False)
    sha = get_git_sha()
    assert isinstance(sha, str)
    assert len(sha) >= 3
