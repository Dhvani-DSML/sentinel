import io
import os
import tarfile
import shutil
import subprocess
from pathlib import Path

import pytest

WEBSITE = Path(__file__).resolve().parents[2] / "website"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def nexus_repo(tmp_path: Path) -> Path:
    """Fresh disposable copy of Nexus as a Git repo with a baseline commit.

    node_modules is symlinked (it is gitignored and never modified) so builds run offline.
    """
    repo = tmp_path / "nexus"
    baseline = _baseline_ref()
    if baseline:
        # website/ is itself a Git repo once SENTINEL has run on it, and its working tree may be on a
        # sentinel/* branch with agent edits. Tests must start from the pristine baseline instead.
        repo.mkdir()
        archive = subprocess.run(["git", "archive", "--format=tar", baseline], cwd=WEBSITE,
                                 check=True, capture_output=True).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(repo, filter="data")
    else:
        shutil.copytree(WEBSITE, repo, ignore=shutil.ignore_patterns("node_modules", "dist", ".git"))
    nm = WEBSITE / "node_modules"
    if nm.exists():
        os.symlink(nm, repo / "node_modules", target_is_directory=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "baseline")
    return repo


@pytest.fixture
def git():
    return _git


requires_node_modules = pytest.mark.skipif(not (WEBSITE / "node_modules").exists(),
                                           reason="run `npm install` in website/ first")


def _baseline_ref() -> str | None:
    """The committed baseline of website/ (main or master), if website/ is a Git repo."""
    if not (WEBSITE / ".git").exists():
        return None
    for ref in ("main", "master"):
        res = subprocess.run(["git", "rev-parse", "--verify", "-q", ref], cwd=WEBSITE, capture_output=True, text=True)
        if res.returncode == 0:
            return ref
    return None
