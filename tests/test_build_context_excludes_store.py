"""The artefact store never enters git or an image build context.

`artifact-store/` holds every model, source archive, wheel and npm package the
images bake (about 11 GB, fetched once, never pushed). Git must ignore it, and
the Docker build context of the repository root must exclude it, or a plain
`docker build .` would upload the whole store. The frontend image builds from
`frontend/`, which lies beside the store, never above it.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: this gate reads files only."""
    yield


def _check_ignore(root: Path, path: str) -> int:
    return subprocess.run(
        ["git", "-C", str(root), "check-ignore", "-q", path], check=False
    ).returncode


def test_git_ignores_the_store(tmp_path):
    """Judged in a scratch repository holding only this `.gitignore`, so the
    check also runs on a commit export (tools/check.sh), which has no `.git`."""

    if shutil.which("git") is None:
        pytest.fail("git is not installed")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    shutil.copyfile(REPO / ".gitignore", tmp_path / ".gitignore")
    assert _check_ignore(tmp_path, "artifact-store/x") == 0
    assert _check_ignore(tmp_path, "artifact-store/python/chatterbox-wheels-cpu/a.whl") == 0
    assert _check_ignore(tmp_path, "artifact-store/npm/chatterbox-frontend/a.tgz") == 0
    # Anchored: a folder of that name below the root is not the store.
    assert _check_ignore(tmp_path, "docker/artifact-store/x") == 1


def test_the_docker_build_context_excludes_the_store():
    """The store line must come after every `!` line of the root .dockerignore,
    or a later re-include (`!assets/default-voices/*.wav`) could let part of it back in."""

    lines = [
        line.strip()
        for line in (REPO / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert "artifact-store" in lines
    last_include = max((i for i, line in enumerate(lines) if line.startswith("!")), default=-1)
    assert lines.index("artifact-store") > last_include
