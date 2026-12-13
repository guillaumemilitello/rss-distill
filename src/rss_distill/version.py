"""Commit-hash and package version helpers."""

import functools
import os
import shutil
import subprocess
from importlib.metadata import PackageNotFoundError, version

from rss_distill.domain import DomainModel


class BuildInfo(DomainModel):
    """Build and commit-hash metadata for a running service."""

    service: str
    git_sha: str
    package_version: str


@functools.lru_cache(maxsize=1)
def _git_rev_parse_head() -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        return "dev"
    try:
        out = subprocess.check_output(  # noqa: S603
            [git_bin, "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        return out or "dev"
    except (OSError, subprocess.SubprocessError):
        return "dev"


def get_git_sha() -> str:
    """Return commit SHA from RSS_DISTILL_GIT_SHA, local git HEAD, or 'dev'."""
    env_sha = os.environ.get("RSS_DISTILL_GIT_SHA", "").strip()
    if env_sha:
        return env_sha
    return _git_rev_parse_head()


def get_package_version() -> str:
    """Return installed rss-distill package version."""
    try:
        return version("rss-distill")
    except PackageNotFoundError:
        return "0.1.0"


def get_build_info(service_name: str) -> BuildInfo:
    """Return BuildInfo for the given service name."""
    return BuildInfo(
        service=service_name,
        git_sha=get_git_sha(),
        package_version=get_package_version(),
    )
