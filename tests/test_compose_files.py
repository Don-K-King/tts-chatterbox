"""The compose files under docker/ build only Dockerfiles this repository has.

A compose file whose Dockerfile is gone fails at `docker compose build`, long
after the commit that removed it; so does a helper (Makefile, start.py) that
names a compose file that is gone, and so does a reader of a README that does.
Reads files only, writes nothing.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
COMPOSE_FILES = sorted((REPO / "docker").glob("docker-compose*.yml"))
HELPERS = ("Makefile", "start.py", "README.md", "docker/README.md")


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: this gate needs no server."""
    yield


def _builds(compose: Path) -> list[tuple[str, str]]:
    """(context, dockerfile) of every build block, in file order."""

    pairs, context = [], None
    for line in compose.read_text(encoding="utf-8").splitlines():
        found = re.match(r"^\s+context:\s*(\S+)\s*$", line)
        if found:
            context = found.group(1)
            continue
        found = re.match(r"^\s+dockerfile:\s*(\S+)\s*$", line)
        if found:
            assert context is not None, f"{compose.name}: dockerfile without context"
            pairs.append((context, found.group(1)))
            context = None
    return pairs


def test_there_are_compose_files_to_check():
    assert COMPOSE_FILES, (
        "no docker/docker-compose*.yml found - the checks below read nothing"
    )


@pytest.mark.parametrize("compose", COMPOSE_FILES, ids=lambda p: p.name)
def test_every_build_block_names_a_dockerfile_that_exists(compose):
    builds = _builds(compose)
    assert builds, f"{compose.name}: no build block"
    for context, dockerfile in builds:
        path = (compose.parent / context / dockerfile).resolve()
        assert path.is_file(), f"{compose.name}: {context}/{dockerfile} does not exist"


def test_every_compose_file_a_helper_names_exists():
    named = []
    for helper in HELPERS:
        text = (REPO / helper).read_text(encoding="utf-8")
        named += [
            (helper, m) for m in re.findall(r"docker/docker-compose[\w.-]*\.yml", text)
        ]
    missing = [(helper, path) for helper, path in named if not (REPO / path).is_file()]
    assert missing == []
